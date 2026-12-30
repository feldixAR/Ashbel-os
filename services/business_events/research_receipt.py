"""Reuse existing task storage for bounded public research receipts.

No new schedule or dataset. A receipt is a public-search artifact, not a
verified opportunity. Callers must re-screen it against the current CRM, policy
and date. Claim before network I/O to avoid duplicate spend across workers.
"""
import hashlib
import datetime as dt
import json
import os
import re
import uuid

from routing.provider_access import ProviderAccessBlocked

TYPE = "public_opportunity_research_receipt"
PROMPT_REVISION = "three-revenue-channels-v4"
AXES = {"all", "private_homes", "residential_buildings", "referral_partners"}


def configured_domains(axis, *, include_partner=True):
    values = os.getenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "")
    if include_partner and axis in {"all", "referral_partners"}:
        values += "," + os.getenv("ASHBEL_OPPORTUNITY_PARTNER_DOMAINS", "")
    return sorted({d.strip().lower() for d in values.split(",") if d.strip()})


def _identity(areas, today, axis="all", revision=PROMPT_REVISION):
    if axis not in AXES:
        raise ValueError("invalid_revenue_axis")
    domains = configured_domains(axis, include_partner=revision != "three-revenue-channels-v3")
    payload = {"areas": sorted(set(areas)), "domains": domains,
               "day": today.isoformat(), "revision": revision, "axis": axis,
               "model": os.getenv("ASHBEL_OPENAI_SPECIALIST_MODEL", "").strip()}
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, TYPE + ":" + digest)), payload


def _public_signal(signal):
    # Do not retain private names/contacts from a provider result which violates
    # the public-only search contract. The live source screening remains stricter.
    # Scan each field separately: two adjacent ISO dates previously formed
    # a false telephone match across the field boundary (026-12-02 2026).
    # Real contact details in any field still fail closed.
    pattern = r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:\+?972|0)[-\s]?\d(?:[-\s]?\d){7,9}"
    return not any(re.search(pattern, str(value)) for value in signal.values())


def _restore(data):
    if not isinstance(data, dict) or not isinstance(data.get("signals"), list):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    if (not isinstance(data.get("consulted_urls"), list) or not data.get("consulted_urls")
            or not (data.get("provider_trace") or {}).get("provider_response_id")):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    return {**data, "consulted_urls": set(data["consulted_urls"]), "reused": True,
            "source_search_calls": data.get("search_calls", 0), "search_calls": 0}


def _existing_receipt(row, scope):
    if row is None or row.type != TYPE or row.input_data != scope:
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    if row.status == "done":
        return _restore(row.output_data)
    if row.status == "failed":
        # Replay a failed admission/tool receipt without issuing a billable request.
        data = row.output_data
        if not isinstance(data, dict):
            raise ProviderAccessBlocked("public_research_receipt_unverified")
        reason = data.get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,80}", reason):
            direct = data.get("direct_revalidation")
            if isinstance(direct, dict) and direct.get("status") == "verified_previous_sources":
                return _restore_direct(direct, reason, data.get("provider_trace"),
                                       data.get("searched_at"), reused=True)
            if isinstance(data.get("provider_trace"), dict) and reason.startswith("openai_research_"):
                from services.business_events.openai_responses import ProviderResponseError
                error = ProviderResponseError(data["provider_trace"], reason)
            else:
                error = ProviderAccessBlocked(reason)
            error.receipt_reused = True
            error.direct_revalidation_status = (direct or {}).get("status") if isinstance(direct, dict) else None
            raise error
    raise ProviderAccessBlocked("public_research_already_attempted_current_scope")


def research_once(areas, today, fetch, *, axis="all", can_fetch=None, revalidate=None):
    """Return one current-scope receipt or obtain it once, then reuse without billing.

    Exact area/domain/model/prompt/day matches are reusable. The next local day
    permits fresh research so new opportunities can appear. An uncertain
    in-flight or failed search is not retried automatically under the pilot.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from sqlalchemy.exc import IntegrityError
    ident, scope = _identity(areas, today, axis)
    try:
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is not None:
                return _existing_receipt(row, scope)
            if can_fetch is not None and not can_fetch():
                raise ProviderAccessBlocked("public_research_time_budget_exhausted")
            session.add(TaskModel(id=ident, type=TYPE, action="public_research",
                                  input_data=scope, status="running", max_retries=0))
    except IntegrityError:
        # Another worker claimed before this transaction committed. Do not bill.
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is not None:
                return _existing_receipt(row, scope)
        raise ProviderAccessBlocked("public_research_already_attempted_current_scope") from None
    from services.business_events.openai_responses import ProviderResponseError
    try:
        receipt = fetch()
    except (ProviderResponseError, ProviderAccessBlocked) as exc:
        # Admission denial is not a provider attempt. Preserve the exact cause
        # in this same claimed receipt; never retry uncertain paid discovery.
        reason = getattr(exc, "reason", None) or str(exc)
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z_]{1,80}", reason):
            reason = "public_research_unavailable"
        metadata = {"reason": reason, "searched_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        if isinstance(exc, ProviderResponseError):
            metadata["provider_trace"] = exc.trace
        # Optional direct READ of pre-existing receipt sources; no new search,
        # provider invocation, queue, CRM write or permission.
        if revalidate is not None:
            try:
                direct = revalidate()
                metadata["direct_revalidation"] = direct
            except Exception:
                metadata["direct_revalidation"] = {"status": "direct_revalidation_unavailable"}
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is None or row.type != TYPE or row.status != "running" or row.input_data != scope:
                raise ProviderAccessBlocked("public_research_receipt_unverified") from None
            row.output_data = metadata
            row.status = "failed"
        direct = metadata.get("direct_revalidation") or {}
        if direct.get("status") == "verified_previous_sources":
            return _restore_direct(direct, reason, metadata.get("provider_trace"),
                                   metadata["searched_at"], reused=False)
        exc.direct_revalidation_status = direct.get("status")
        raise
    data = {**receipt, "signals": [s for s in receipt["signals"] if _public_signal(s)],
            "consulted_urls": sorted(receipt["consulted_urls"]),
            "searched_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    with get_session() as session:
        row = session.get(TaskModel, ident)
        if row is None or row.type != TYPE or row.status != "running" or row.input_data != scope:
            raise ProviderAccessBlocked("public_research_receipt_unverified")
        row.output_data = data
        row.status = "done"
    return {**data, "consulted_urls": set(data["consulted_urls"]), "reused": False}


def _restore_direct(data, reason, trace, searched_at, *, reused):
    """A direct re-read is not a completed discovery or successful AI receipt."""
    signals = data.get("signals")
    checks = data.get("source_checks")
    consulted = data.get("consulted_urls")
    lineage = data.get("source_lineage")
    if (not isinstance(signals, list) or not 1 <= len(signals) <= 3 or not isinstance(checks, dict)
            or not isinstance(consulted, list) or not consulted or not isinstance(lineage, dict)):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    for signal in signals:
        if not isinstance(signal, dict) or not _public_signal(signal):
            raise ProviderAccessBlocked("public_research_receipt_unverified")
        digest = hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        check, origin = checks.get(digest), lineage.get(digest)
        if (not isinstance(check, dict) or check.get("status") != "verified_current_page"
                or check.get("source_url") != signal.get("source_url") or signal.get("source_url") not in consulted
                or not isinstance(origin, dict) or not origin.get("origin_provider_response_id")
                or not origin.get("source_receipt_id")):
            raise ProviderAccessBlocked("public_research_receipt_unverified")
    return {"signals": signals, "source_checks": checks, "consulted_urls": set(consulted),
            "search_calls": 0, "source_search_calls": 0, "reused": reused,
            "searched_at": searched_at, "provider_trace": trace,
            "method": "direct_revalidation", "discovery_blocked_reason": reason,
            "partial_tool_receipt": False, "direct_revalidation_status": data["status"],
            "direct_source_lineage": data.get("source_lineage", {})}


def revalidate_previous_sources(areas, today, axis, *, deadline, verify=None):
    """Re-read exact source evidence from previous successful public receipts.

    Preserve the original name, excerpt, publication/deadline, and origin. Only
    today's observed date changes, and only a currently corroborated page is
    returned. A prior candidate is carryover, not newly found demand.
    """
    from sqlalchemy import select
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from urllib.parse import urlsplit
    from engines.lead_acquisition_engine import public_opportunity_url
    from services.business_events.openai_responses import PUBLIC_RESEARCH_FIELDS, _verify_public_sources
    import time
    domains = configured_domains(axis)
    if not domains:
        return {"status": "direct_sources_not_configured"}
    if deadline - time.monotonic() <= 1:
        return {"status": "direct_revalidation_time_exhausted"}
    kinds = {"private_homes": {"private_home"},
             "residential_buildings": {"residential_project", "aluminum_rfq"},
             "referral_partners": {"referral_partner"}}
    signals, consulted, seen, lineage = [], set(), set(), {}
    scopes = {}
    # One bounded DB read, exact scope/day and successful provider lineage.
    # Same-day other-axis "all" receipts and last 7 days only.
    for days in range(0, 8):
        for candidate_axis in (axis, "all"):
            for revision in (PROMPT_REVISION, "three-revenue-channels-v3"):
                if days == 0 and candidate_axis == axis and revision == PROMPT_REVISION:
                    continue
                ident, scope = _identity(areas, today - dt.timedelta(days=days), candidate_axis, revision)
                scopes[ident] = scope
    with get_session() as session:
        rows = session.execute(select(TaskModel).where(
            TaskModel.id.in_(tuple(scopes)), TaskModel.type == TYPE,
            TaskModel.status == "done")).scalars().all()
        receipts = {row.id: row for row in rows}
        for ident, scope in scopes.items():
            row = receipts.get(ident)
            if row is None or row.input_data != scope:
                continue
            try:
                prior = _restore(row.output_data)
            except ProviderAccessBlocked:
                continue
            for raw in prior["signals"]:
                if (not isinstance(raw, dict) or set(raw) != set(PUBLIC_RESEARCH_FIELDS)
                        or any(not isinstance(value, str) for value in raw.values())
                        or raw["kind"] not in kinds[axis] or raw["city"] not in areas
                        or not _public_signal(raw)):
                    continue
                try:
                    url = public_opportunity_url(raw["source_url"])
                    host = urlsplit(url).hostname
                    if (url not in prior["consulted_urls"] or not host
                            or not any(host == d or host.endswith("." + d) for d in domains)):
                        continue
                    # Do not re-read already expired/future evidence; do not
                    # transform an undated building into a current prospect.
                    published = dt.date.fromisoformat(raw["published_date"]) if raw["published_date"] else None
                    if (published is None and raw["kind"] != "referral_partner"
                            or published is not None and (published > today or (today - published).days > 90)
                            or raw["deadline"] and dt.date.fromisoformat(raw["deadline"]) <= today):
                        continue
                    identity = (raw["project_name"].casefold(), raw["city"].casefold(), url,
                                material_evidence_signature(raw))
                    if identity in seen:
                        continue
                    seen.add(identity)
                    candidate = {**raw, "source_url": url, "observed_date": today.isoformat()}
                    signals.append(candidate)
                    digest = hashlib.sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                    lineage[digest] = {"source_receipt_id": ident, "source_day": scope["day"],
                                       "origin_provider_response_id": prior["provider_trace"]["provider_response_id"]}
                    consulted.add(url)
                    # Only a previously consulted exact contact page can be read;
                    # independent source verifier retains its allowlist checks.
                    if raw["contact_page_url"] in prior["consulted_urls"]:
                        consulted.add(raw["contact_page_url"])
                    if len(signals) == 3:
                        break
                except (ValueError, TypeError):
                    continue
            if len(signals) == 3:
                break
    if not signals:
        return {"status": "no_previous_source_evidence"}
    checks = (verify or _verify_public_sources)(signals, consulted, domains, deadline)
    validated, validated_digests = [], set()
    for signal in signals:
        digest = hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        check = checks.get(digest, {})
        try:
            checked = datetime.fromisoformat(check.get("checked_at", ""))
            current = checked.tzinfo is not None and checked.astimezone(ZoneInfo("Asia/Jerusalem")).date() == today
        except (ValueError, TypeError):
            current = False
        if (check.get("status") == "verified_current_page" and check.get("source_url") == signal["source_url"]
                and current):
            validated.append(signal)
            validated_digests.add(digest)
    if not validated:
        return {"status": "previous_sources_not_currently_verified"}
    return {"status": "verified_previous_sources", "signals": validated,
            "consulted_urls": sorted(consulted),
            "source_checks": {key: value for key, value in checks.items() if key in validated_digests},
            "source_lineage": {key: value for key, value in lineage.items() if key in validated_digests},
            "previous_signals_checked": len(signals), "new_discovery": False}


def material_evidence_signature(signal):
    """Hash public material fields; identity/date alone cannot prove no change."""
    import unicodedata
    saved = signal.get("evidence_signature")
    if isinstance(saved, str) and re.fullmatch(r"[0-9a-f]{64}", saved):
        return saved
    if not isinstance(signal.get("evidence_text"), str) or not signal["evidence_text"].strip():
        return None  # historical identity-only hint, not proof of repetition
    fields = ("evidence_text", "contact_page_url", "contact_route", "contact_evidence")
    values = [" ".join(unicodedata.normalize("NFKC", str(signal.get(k) or "")).casefold().split())
              for k in fields]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def fair_axis_order(areas, today, rotated):
    """Use exact existing receipt claims, not a second scheduler or queue.

    An axis skipped due to exhausted wall time has no claim. Prefer the
    oldest attempt (including failed/in-flight) on subsequent permitted
    business days. Today’s claimed receipts remain reusable.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    last = {axis: 8 for axis in rotated}
    with get_session() as db:
        for days in range(1, 8):
            for axis in rotated:
                if last[axis] != 8:
                    continue
                ident, scope = _identity(areas, today - dt.timedelta(days=days), axis)
                row = db.get(TaskModel, ident)
                if (row is not None and row.type == TYPE and row.input_data == scope
                        and row.status in {"done", "failed", "running"}):
                    # A known pre-provider denial is not a discovery attempt.
                    data = row.output_data or {}
                    if (row.status == "failed" and not data.get("provider_trace")
                            and data.get("reason") in {"openai_pilot_lifetime_limit",
                                "openai_plan_access_pending", "openai_pilot_model_not_allowed",
                                "openai_pilot_durable_budget_unavailable",
                                "openai_pilot_budget_ledger_unverified", "openai_provider_not_configured",
                                "openai_research_not_enabled", "public_research_domains_not_configured",
                                "public_research_time_budget_exhausted"}):
                        continue
                    last[axis] = days
    return tuple(sorted(rotated, key=lambda axis: -last[axis]))


def recently_reviewed(areas, today, *, axis="all"):
    """Return public source identities from the previous two local days.

    This is a search hint, not evidence that a page is unchanged. Distinct
    projects sharing a URL are not excluded. Never read the customer CRM here.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    result = []
    with get_session() as db:
        for days in (0, 1, 2):
            for candidate_axis in (("all", axis) if axis != "all" else tuple(sorted(AXES))):
                for revision in (PROMPT_REVISION, "three-revenue-channels-v3"):
                    if days == 0 and candidate_axis == axis and revision == PROMPT_REVISION:
                        continue  # current claim is not a completed receipt
                    ident, scope = _identity(areas, today - dt.timedelta(days=days), candidate_axis, revision)
                    row = db.get(TaskModel, ident)
                    if row is None or row.type != TYPE or row.input_data != scope or row.status != "done":
                        continue
                    for signal in _restore(row.output_data)["signals"]:
                        if not isinstance(signal, dict) or not _public_signal(signal):
                            continue
                        item = {k: signal.get(k, "") for k in ("project_name","city","project_stage",
                                                               "source_url","published_date","deadline","kind")}
                        item["evidence_signature"] = material_evidence_signature(signal)
                        if item not in result:
                            result.append(item)
    return result


def research_axis_for_question(question):
    """Select a single explicit revenue channel; ambiguous/multi stays all."""
    q = question if isinstance(question, str) else ""
    matches = []
    if re.search(r"בתי[ם]? פרטיי[ם]?|בית פרטי|וילות|וילה|בנייה פרטית", q):
        matches.append("private_homes")
    if re.search(r"בנייני? מגורים|בניין מגורים|קבלן אלומיניום לבניין|בנייה רוויה", q):
        matches.append("residential_buildings")
    if re.search(r"שותפי? הפני[הו]|שותף הפניה|מפקחים|אדריכלים|מעצבים|חברות ניהול פרויקטים", q):
        matches.append("referral_partners")
    return matches[0] if len(matches) == 1 else "all"
