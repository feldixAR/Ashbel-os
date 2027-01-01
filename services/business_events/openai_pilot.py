"""Lifetime spend admission for the explicitly approved OpenAI pilot.

Reuse the existing PostgreSQL tasks ledger; no queue, recurring reset or new
database schema. Commit a conservative reservation before network I/O. An
unverified/failed response never releases its reservation, even after restart.
"""
import os
from routing.provider_access import ProviderAccessBlocked

MODEL = "gpt-6-luna"
LEDGER_TYPE = "openai_pilot_reservation"
LIMIT_MICRO_USD = 4_750_000  # $5 authorization less $0.25 safety margin
MAX_CALLS = 300
MAX_RESEARCH_CALLS = 40
LOCK_ID = 6026122805
# Upper bounds: 1.05M context, 1 or <=3 inference passes (2 web calls).
# Reserve at $0.25 / 1M input, $0.75 / 1M output, $0.01 per web call.
# These exceed the current standard short-context rates, including cache
# writes and long-context uplift. No other tools or service tiers are allowed.
TEXT_HOLD = 270_000
SEARCH_HOLD = 850_000


def authorize(model):
    if (os.getenv("ASHBEL_OPENAI_PILOT_ENABLED", "").lower() != "true"
            or os.getenv("ASHBEL_SPECIALIST_PROVIDER", "").lower() != "openai"):
        raise ProviderAccessBlocked("openai_plan_access_pending")
    if model != MODEL:
        raise ProviderAccessBlocked("openai_pilot_model_not_allowed")


def _locked(session):
    from sqlalchemy import text
    if session.bind.dialect.name != "postgresql":
        raise ProviderAccessBlocked("openai_pilot_durable_budget_unavailable")
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_ID})


def _amount(row):
    value = (row.output_data or {}).get("guard_micro_usd")
    if type(value) is not int or value < 0:
        raise ProviderAccessBlocked("openai_pilot_budget_ledger_unverified")
    return value


def _ledger_summary(rows):
    """Same admission math as reserve; distinguish guarded holds from metered estimates."""
    held = metered = settled_count = research_count = 0
    for row in rows:
        amount = _amount(row)
        if row.action == "research":
            research_count += 1
        if (row.output_data or {}).get("settled") is True:
            metered += amount
            settled_count += 1
        else:
            held += amount
    total = held + metered
    def denials(research):
        # Preserve primary admission reason precedence, but do not conceal
        # simultaneous limits. This is guard arithmetic, not billing truth.
        return [code for code, active in (
            ("request_count_limit", len(rows) >= MAX_CALLS),
            ("research_count_limit", research and research_count >= MAX_RESEARCH_CALLS),
            ("guarded_amount_limit", total + (SEARCH_HOLD if research else TEXT_HOLD) > LIMIT_MICRO_USD),
        ) if active]
    research_denials, text_denials = denials(True), denials(False)
    return {
        "status": "verified_guard_ledger", "actual_billing_verified": False,
        "guard_limit_micro_usd": LIMIT_MICRO_USD, "guarded_micro_usd": total,
        "unsettled_hold_micro_usd": held, "settled_guard_estimate_micro_usd": metered,
        "reservations": len(rows), "settled_reservations": settled_count,
        "unsettled_reservations": len(rows) - settled_count,
        "research_reservations": research_count,
        "request_limit": MAX_CALLS, "research_request_limit": MAX_RESEARCH_CALLS,
        "remaining_requests": max(0, MAX_CALLS - len(rows)),
        "remaining_research_reservations": max(0, MAX_RESEARCH_CALLS - research_count),
        "remaining_guard_micro_usd": max(0, LIMIT_MICRO_USD - total),
        "research_reservation_hold_micro_usd": SEARCH_HOLD,
        "text_reservation_hold_micro_usd": TEXT_HOLD,
        "research_admission_blocker": next(iter(research_denials), None),
        "text_admission_blocker": next(iter(text_denials), None),
        "research_admission_blockers": research_denials,
        "text_admission_blockers": text_denials,
    }


def public_guard_diagnostic(snapshot):
    """Privacy-safe historical guard receipt, not a live read or billing report."""
    if not isinstance(snapshot, dict):
        return None
    statuses = {"verified_guard_ledger", "blocked"}
    reasons = {"openai_pilot_durable_budget_unavailable", "openai_pilot_budget_ledger_unverified"}
    limits = {"request_count_limit", "research_count_limit", "guarded_amount_limit"}
    status = snapshot.get("status")
    if not isinstance(status, str) or status not in statuses:
        return None
    out = {"status": status, "actual_billing_verified": False}
    if status == "blocked":
        reason = snapshot.get("reason")
        out["reason"] = reason if isinstance(reason, str) and reason in reasons else "unclassified"
        return out
    for field in (
        "guard_limit_micro_usd", "guarded_micro_usd", "unsettled_hold_micro_usd",
        "settled_guard_estimate_micro_usd", "reservations", "settled_reservations",
        "unsettled_reservations", "research_reservations", "request_limit",
        "research_request_limit", "remaining_requests", "remaining_research_reservations",
        "remaining_guard_micro_usd", "research_reservation_hold_micro_usd",
        "text_reservation_hold_micro_usd",
    ):
        value = snapshot.get(field)
        out[field] = value if type(value) is int and 0 <= value <= 10**9 else None
    for kind in ("research", "text"):
        key = f"{kind}_admission_blocker"
        value = snapshot.get(key)
        out[key] = value if isinstance(value, str) and value in limits else None
        values = snapshot.get(key+"s")
        if isinstance(values, list):
            out[key+"s"] = list(dict.fromkeys(v for v in values if isinstance(v, str) and v in limits))
        else:
            # Earlier receipts prove only their primary denial, not the
            # absence of other simultaneously exhausted limits.
            out[key+"s"] = None
    return out


def budget_snapshot():
    """Read existing guard ledger only; no reservation, settlement or provider call."""
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    try:
        with get_session() as session:
            _locked(session)
            rows = session.query(TaskModel).filter_by(type=LEDGER_TYPE).all()
            return _ledger_summary(rows)
    except ProviderAccessBlocked as exc:
        return {"status": "blocked", "reason": str(exc), "actual_billing_verified": False}
    except Exception:
        return {"status": "blocked", "reason": "openai_pilot_durable_budget_unavailable",
                "actual_billing_verified": False}


def reserve(model, *, research=False):
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.storage.models.base import new_uuid
    authorize(model)
    hold = SEARCH_HOLD if research else TEXT_HOLD
    try:
        with get_session() as session:
            _locked(session)
            rows = session.query(TaskModel).filter_by(type=LEDGER_TYPE).all()
            summary = _ledger_summary(rows)
            if summary["research_admission_blocker" if research else "text_admission_blocker"]:
                raise ProviderAccessBlocked("openai_pilot_lifetime_limit")
            ident = new_uuid()
            # Done means bookkeeping, not business work or successful API call.
            session.add(TaskModel(id=ident, type=LEDGER_TYPE,
                                  action="research" if research else "text",
                                  status="done", model_used=model, max_retries=0,
                                  output_data={"guard_micro_usd": hold, "settled": False}))
        return ident
    except ProviderAccessBlocked:
        raise
    except Exception:
        raise ProviderAccessBlocked("openai_pilot_durable_budget_unavailable") from None


def settle(ident, response):
    """Release only unused reserve on a completed, metered provider receipt."""
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    usage = getattr(response, "usage", None)
    inp = getattr(usage, "input_tokens", None)
    out = getattr(usage, "output_tokens", None)
    total = getattr(usage, "total_tokens", None)
    if (getattr(response, "status", None) != "completed"
            or getattr(response, "model", None) != MODEL
            or not getattr(response, "id", None)
            or type(inp) is not int or type(out) is not int
            or type(total) is not int or total != inp + out
            or inp < 1 or out < 0):
        return
    try:
        with get_session() as session:
            _locked(session)
            row = session.get(TaskModel, ident)
            if row is None or row.type != LEDGER_TYPE or row.output_data.get("settled"):
                return
            # Count the maximum allowed search fee even on fewer tool calls.
            # Integer microdollars and upward rounding avoid float drift.
            amount = (inp + 3 * out + 3) // 4
            if row.action == "research":
                amount += 20_000
            if amount > _amount(row):
                # Unexpected usage: consume the whole remaining pilot budget,
                # rather than allow any further calls.
                amount = max(amount, LIMIT_MICRO_USD)
            row.output_data = {"guard_micro_usd": amount, "settled": True,
                               "provider_response_id": response.id}
            row.tokens_input, row.tokens_output = inp, out
    except Exception:
        # The already-committed reservation is still charged in the guard.
        return


def _quota_explanation(reservations, research_receipts):
    """Explain the existing ledger without inferring actual provider billing.

    Provider IDs are used only locally for deduplication/reconciliation; they
    never appear in the returned aggregate.
    """
    from collections import Counter
    summary = _ledger_summary(reservations)
    kinds = {}
    settled_ids = set()
    def natural(value):
        return type(value) is int and value >= 0
    for kind in ("research", "text"):
        records = [r for r in reservations if r.action == kind]
        settled = [r for r in records if (r.output_data or {}).get("settled") is True]
        metered = [r for r in settled if natural(r.tokens_input) and natural(r.tokens_output)]
        settled_ids.update(r.output_data["provider_response_id"] for r in settled
                           if isinstance(r.output_data.get("provider_response_id"),str)
                           and r.output_data["provider_response_id"])
        kinds[kind] = {
            "reservation_count": len(records), "settled_count":len(settled),
            "unsettled_count":len(records)-len(settled),
            "unsettled_hold_micro_usd":sum(_amount(r) for r in records if r not in settled),
            "settled_guard_estimate_micro_usd":sum(_amount(r) for r in settled),
            "settled_metered_count":len(metered),
            "settled_input_tokens":sum(r.tokens_input for r in metered),
            "settled_output_tokens":sum(r.tokens_output for r in metered),
        }
    if sum(k["reservation_count"] for k in kinds.values()) != len(reservations):
        raise ProviderAccessBlocked("openai_pilot_budget_ledger_unverified")
    statuses, reasons, responses, tools = Counter(), Counter(), Counter(), Counter()
    allowed_reasons = {
        "openai_pilot_lifetime_limit", "public_research_direct_evidence_preferred",
        "public_research_source_focus_direct_only", "public_research_time_budget_exhausted",
        "openai_plan_access_pending", "openai_pilot_durable_budget_unavailable",
        "openai_pilot_budget_ledger_unverified", "openai_pilot_model_not_allowed",
        "openai_research_not_enabled", "openai_provider_not_configured",
        "openai_research_response_incomplete", "openai_research_tool_missing_or_excess",
        "openai_research_tool_incomplete", "openai_research_payload_unverified",
    }
    no_provider_reasons = allowed_reasons - {r for r in allowed_reasons if r.startswith("openai_research_") and r != "openai_research_not_enabled"}
    # Treat only explicit admission failures as no-provider. Empty or unknown
    # traces (e.g. interrupted before receipt) are not free/zero-cost calls.
    traces, duplicate_count, unknown_count, denied_count = {}, 0, 0, 0
    conflicting = set()
    for row in research_receipts:
        data = row.output_data or {}
        status = row.status if row.status in {"done","failed","running"} else "other"
        statuses[status] += 1
        reason = data.get("reason")
        reasons[reason if isinstance(reason,str) and reason in allowed_reasons else "other_or_missing"] += 1
        trace = data.get("provider_trace")
        ident = trace.get("provider_response_id") if isinstance(trace,dict) and trace.get("provider")=="openai" else None
        if not isinstance(ident,str) or not ident:
            if isinstance(reason,str) and reason in no_provider_reasons and not trace:
                denied_count += 1
            else:
                unknown_count += 1
            continue
        usage = trace.get("measured_usage") or {}
        tool = trace.get("research_tool_receipt") or {}
        if not isinstance(usage,dict) or not isinstance(tool,dict):
            usage,tool = {},{}
        response_status = tool.get("response_status")
        if not isinstance(response_status,str) or response_status not in {"completed","failed","incomplete","in_progress","queued","cancelled"}:
            response_status = "unknown"
        count_status = tool.get("count_status")
        if not isinstance(count_status,str) or count_status not in {"within_limit","excess","missing"}:
            count_status = "unknown"
        inp,out,total = (usage.get(k) for k in ("input_tokens","output_tokens","total_tokens"))
        used = (inp,out) if all(natural(v) for v in (inp,out,total)) and inp+out==total else None
        count = tool.get("search_calls")
        measurement = (response_status,count_status,used,count if natural(count) and count_status in {"within_limit","excess"} else None)
        if ident in traces:
            duplicate_count += 1
            if traces[ident]!=measurement:
                conflicting.add(ident)
        else:
            traces[ident]=measurement
    metered_count = input_tokens = output_tokens = measured_tools = tool_count = matched = 0
    for ident,(status,count_status,used,count) in traces.items():
        if ident in conflicting:
            continue
        responses[status] += 1
        tools[count_status] += 1
        if used is not None:
            metered_count += 1
            input_tokens += used[0]
            output_tokens += used[1]
        if count is not None:
            measured_tools += 1
            tool_count += count
        matched += ident in settled_ids
    return {
        "status":"verified_durable_ledger", "actual_billing_verified":False,
        "guard":public_guard_diagnostic(summary), "reservation_kinds":kinds,
        "historical_research_receipts":{
            "scope_receipt_count":len(research_receipts), "scope_status_counts":dict(statuses),
            "scope_reason_counts":dict(reasons), "explicit_no_provider_count":denied_count,
            "unknown_provider_outcome_count":unknown_count, "unique_provider_trace_count":len(traces),
            "duplicate_provider_trace_count":duplicate_count, "conflicting_provider_trace_count":len(conflicting),
            "response_status_counts":dict(responses), "tool_count_status_counts":dict(tools),
            "metered_trace_count":metered_count, "observed_input_tokens":input_tokens,
            "observed_output_tokens":output_tokens, "measured_tool_trace_count":measured_tools,
            "observed_tool_calls":tool_count, "matched_settled_reservation_count":matched,
            "unmatched_nonconflicting_trace_count":len(traces)-len(conflicting)-matched,
            "usage_not_additive_to_guard_estimates":True,
        }
    }


def quota_explanation_snapshot():
    """Single SELECT snapshot of exact durable ledgers; no locks, writes or model calls."""
    from types import SimpleNamespace
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.business_events.research_receipt import TYPE
    try:
        with get_session() as session:
            if session.bind.dialect.name != "postgresql":
                raise ProviderAccessBlocked("openai_pilot_durable_budget_unavailable")
            # Select only financial/trace metadata, not source URLs, signals,
            # prompts or customer input. One statement gives a coherent view.
            output = TaskModel.output_data
            rows = session.query(TaskModel.type,TaskModel.action,TaskModel.status,
                TaskModel.tokens_input,TaskModel.tokens_output,
                output["guard_micro_usd"],output["settled"],output["provider_response_id"],
                output["provider_trace"],output["reason"]).filter(
                TaskModel.type.in_((LEDGER_TYPE,TYPE))).all()
            reservations,receipts=[],[]
            for row in rows:
                kind,action,status,inp,out,amount,settled,ident,trace,reason=row
                target = reservations if kind==LEDGER_TYPE else receipts
                target.append(SimpleNamespace(action=action,status=status,tokens_input=inp,tokens_output=out,
                    output_data={"guard_micro_usd":amount,"settled":settled,"provider_response_id":ident}
                    if kind==LEDGER_TYPE else {"provider_trace":trace,"reason":reason}))
            return _quota_explanation(reservations,receipts)
    except ProviderAccessBlocked as exc:
        return {"status":"blocked","reason":str(exc),"actual_billing_verified":False}
    except Exception:
        return {"status":"blocked","reason":"openai_pilot_durable_budget_unavailable","actual_billing_verified":False}
