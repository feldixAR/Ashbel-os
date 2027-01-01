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


def public_source_configuration_diagnostic():
    """Report actual config shape only; never disclose arbitrary env values."""
    flags = {name: os.getenv(name, "").lower() == "true" for name in (
        "ASHBEL_OPENAI_PILOT_ENABLED", "ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED",
        "ASHBEL_AI_SPECIALISTS_ENABLED", "ASHBEL_MANAGEMENT_AI_ENABLED",
    )}
    def valid_domain(domain):
        # ASCII public-DNS-shaped labels only, no credentials/URLs/ports/IPs,
        # reserved/internal suffixes or accidental arbitrary configuration text.
        if not isinstance(domain,str) or not 1 <= len(domain) <= 253:
            return False
        labels = domain.split(".")
        suffix = labels[-1]
        return (len(labels) >= 2 and suffix not in {
                    "local","localhost","test","invalid","example","internal","onion","lan"}
                and bool(re.fullmatch(r"(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})",suffix))
                and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",label)
                        for label in labels))
    axes = {}
    for axis in ("private_homes","residential_buildings","referral_partners"):
        raw = configured_domains(axis)
        valid = [name for name in raw if valid_domain(name)]
        axes[axis] = {"domains":valid[:50],"valid_domain_count":len(valid),
                      "invalid_or_nonpublic_shape_count":len(raw)-len(valid),
                      "omitted_valid_count":max(0,len(valid)-50)}
    return {"ai_flags":flags,"configured_public_domains_by_axis":axes,
            "dns_resolution_verified":False,"source_access_verified":False}


def _identity(areas, today, axis="all", revision=PROMPT_REVISION, source_focus=None):
    if axis not in AXES:
        raise ValueError("invalid_revenue_axis")
    domains = configured_domains(axis, include_partner=revision != "three-revenue-channels-v3")
    payload = {"areas": sorted(set(areas)), "domains": domains,
               "day": today.isoformat(), "revision": revision, "axis": axis,
               "model": os.getenv("ASHBEL_OPENAI_SPECIALIST_MODEL", "").strip()}
    if source_focus is not None:
        if source_focus not in domains:
            raise ValueError("source_focus_not_configured")
        payload["source_focus"] = source_focus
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
            if isinstance(direct, dict) and direct.get("status") in {"verified_previous_sources", "verified_direct_sources", "structured_source_scanned"}:
                return _restore_direct(direct, reason, data.get("provider_trace"),
                                       data.get("continued_at") or data.get("searched_at"), reused=True)
            if isinstance(data.get("provider_trace"), dict) and reason.startswith("openai_research_"):
                from services.business_events.openai_responses import ProviderResponseError
                error = ProviderResponseError(data["provider_trace"], reason)
            else:
                error = ProviderAccessBlocked(reason)
            error.receipt_reused = True
            error.direct_revalidation_status = (direct or {}).get("status") if isinstance(direct, dict) else None
            error.structured_source_failure = (direct or {}).get("structured_source_failure") if isinstance(direct, dict) else None
            error.alum_tender_coverage=(direct or {}).get("alum_tender_coverage",[]) if isinstance(direct,dict) else []
            error.remaining_url_count=(direct or {}).get("remaining_url_count") if isinstance(direct,dict) else None
            error.direct_attempt_count=len((direct or {}).get("attempts",[])) if isinstance(direct,dict) and isinstance(direct.get("attempts",[]),list) else None
            raise error
    raise ProviderAccessBlocked("public_research_already_attempted_current_scope")


# Only an explicit no-provider admission outcome is eligible. A provider
# response error or an uncertain, running receipt is never retried here.
_DIRECT_CONTINUATION_REASONS = {
    "openai_pilot_lifetime_limit", "public_research_source_focus_direct_only",
    "openai_plan_access_pending", "openai_pilot_durable_budget_unavailable",
    "openai_pilot_budget_ledger_unverified", "openai_research_not_enabled",
    "openai_provider_not_configured", "openai_pilot_model_not_allowed",
    "public_research_time_budget_exhausted", "public_research_direct_only",
    "public_research_direct_evidence_preferred",
}
_DIRECT_PARTIAL_STATES = {"direct_scan_partial_no_qualified", "focused_scan_partial"}
_DIRECT_POSITIVE_STATES = {"verified_previous_sources", "verified_direct_sources", "structured_source_scanned"}


def _resumable_direct(direct):
    if not isinstance(direct,dict) or direct.get("continuation_stalled") is True:
        return False
    status=direct.get("status")
    if status not in _DIRECT_PARTIAL_STATES and not (status in _DIRECT_POSITIVE_STATES and direct.get("direct_scan_partial") is True):
        return False
    remaining=direct.get("remaining_url_count")
    return remaining is None or type(remaining) is int and remaining > 0


def _direct_continuation_allowed(row, scope):
    if row.type != TYPE or row.input_data != scope or row.status != "failed":
        return False
    data = row.output_data or {}
    if (not isinstance(data, dict) or data.get("reason") not in _DIRECT_CONTINUATION_REASONS
            or data.get("provider_trace")):
        return False
    direct = data.get("direct_revalidation") or {}
    # A partial positive receipt is not complete coverage. Keep its verified
    # evidence while continuing only unvisited permitted inputs; an attempted
    # unavailable source with zero remaining URLs is terminal for this scope.
    return _resumable_direct(direct)


def _continue_direct_receipt(ident, scope, generation, previous, revalidate):
    """Resume only direct evidence I/O using the already claimed receipt.

    Preserve the original provider admission reason and timestamp. The claim
    is exclusive; an interrupted continuation remains running and is never
    automatically repeated. The paid fetch callback is not reachable.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    metadata = dict(previous)
    try:
        direct = revalidate()
        if not isinstance(direct, dict):
            raise ValueError("invalid_direct_continuation")
    except Exception:
        with get_session() as session:
            row = session.get(TaskModel, ident)
            checkpoint = (row.output_data or {}).get("direct_revalidation", {}) if row else {}
        # Unknown interruption must not create a loop of network reads.
        prior = metadata.get("direct_revalidation") or {}
        if prior.get("status") in _DIRECT_POSITIVE_STATES:
            # A failed continuation cannot erase earlier verified same-day
            # signals or turn partial evidence into complete coverage.
            direct = {**prior, "attempts":checkpoint.get("attempts",prior.get("attempts",[])),
                      "links":checkpoint.get("links",prior.get("links",[])),
                      "direct_scan_partial":True,"continuation_stalled":True}
        else:
            direct = {**checkpoint, "status": "direct_revalidation_unavailable"}
    if _resumable_direct(direct):
        old = metadata.get("direct_revalidation") or {}
        def attempted_ids(value):
            return {a.get("id") for a in value.get("attempts", []) if isinstance(a, dict)}
        if not attempted_ids(direct) - attempted_ids(old):
            # An empty/expired bounded window is not progress. Leave truthful
            # partial coverage, but don't loop on the same unchanged cursor.
            direct["continuation_stalled"] = True
    metadata["direct_revalidation"] = direct
    metadata["continued_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    with get_session() as session:
        row = session.get(TaskModel, ident)
        if (row is None or row.type != TYPE or row.status != "running"
                or row.input_data != scope or row.retry_count != generation):
            raise ProviderAccessBlocked("public_research_receipt_unverified") from None
        row.output_data = metadata
        row.status = "failed"
    reason = metadata["reason"]
    if direct.get("status") in {"verified_previous_sources", "verified_direct_sources", "structured_source_scanned"}:
        return _restore_direct(direct, reason, metadata.get("provider_trace"),
                               metadata["continued_at"], reused=False)
    exc = ProviderAccessBlocked(reason)
    exc.direct_revalidation_status = direct.get("status")
    exc.structured_source_failure = direct.get("structured_source_failure")
    exc.alum_tender_coverage = direct.get("alum_tender_coverage", [])
    exc.remaining_url_count = direct.get("remaining_url_count")
    exc.direct_attempt_count = len(direct.get("attempts", [])) if isinstance(direct.get("attempts", []), list) else None
    raise exc


def research_once(areas, today, fetch, *, axis="all", can_fetch=None, revalidate=None, prefer_direct=False, source_focus=None):
    """Return one current-scope receipt or obtain it once, then reuse without billing.

    Exact area/domain/model/prompt/day matches are reusable. The next local day
    permits fresh research so new opportunities can appear. An uncertain
    in-flight or failed paid search is never retried. A proven admission-denied
    partial direct scan may continue unvisited URLs in the same receipt.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from sqlalchemy.exc import IntegrityError
    ident, scope = _identity(areas, today, axis, source_focus=source_focus)
    resuming = None
    try:
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is not None:
                if (revalidate is None or not _direct_continuation_allowed(row, scope)
                        or (can_fetch is not None and not can_fetch())):
                    return _existing_receipt(row, scope)
                previous = dict(row.output_data)
                generation = row.retry_count
                # CAS on the existing attempt generation and status; don't
                # compare JSON columns (PostgreSQL JSON has no equality).
                changed = session.query(TaskModel).filter_by(
                    id=ident, type=TYPE, status="failed", retry_count=generation).update(
                    {TaskModel.status: "running", TaskModel.retry_count: generation + 1},
                    synchronize_session=False)
                if changed != 1:
                    raise ProviderAccessBlocked("public_research_already_attempted_current_scope")
                resuming = (generation + 1, previous)
            else:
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
    if resuming is not None:
        return _continue_direct_receipt(ident, scope, *resuming, revalidate)
    from services.business_events.openai_responses import ProviderResponseError
    direct_first = None
    if prefer_direct and revalidate is not None:
        try:
            direct_first = revalidate()
        except Exception:
            # Do not lose a checkpoint or mislabel unavailable direct sources.
            with get_session() as session:
                row = session.get(TaskModel, ident)
                direct_first = {**((row.output_data or {}).get("direct_revalidation", {}) if row else {}),
                                "status": "direct_revalidation_unavailable"}
    try:
        if ((direct_first or {}).get("status") in {"verified_direct_sources", "structured_source_scanned"}
                or (direct_first or {}).get("structured_sources")):
            # The existing direct evidence path suffices for this bounded
            # review; no provider admission or invocation is necessary.
            raise ProviderAccessBlocked("public_research_direct_evidence_preferred")
        receipt = fetch()
    except (ProviderResponseError, ProviderAccessBlocked) as exc:
        # Admission denial is not a provider attempt. Preserve the exact cause
        # in this same claimed receipt; never retry uncertain paid discovery.
        reason = getattr(exc, "reason", None) or str(exc)
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z_]{1,80}", reason):
            reason = "public_research_unavailable"
        metadata = {"reason": reason, "searched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    **({"direct_revalidation": direct_first} if direct_first is not None else {})}
        if isinstance(exc, ProviderResponseError):
            metadata["provider_trace"] = exc.trace
        # Preserve admission/provider outcome before direct network I/O. A
        # process interruption must not trigger another paid request.
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is None or row.type != TYPE or row.status != "running" or row.input_data != scope:
                raise ProviderAccessBlocked("public_research_receipt_unverified") from None
            row.output_data = metadata
        if revalidate is not None:
            try:
                direct = direct_first if direct_first is not None else revalidate()
                metadata["direct_revalidation"] = direct
            except Exception:
                # Retain progress checkpoints even if the direct reader fails.
                with get_session() as session:
                    saved = session.get(TaskModel, ident)
                    direct = (saved.output_data or {}).get("direct_revalidation", {}) if saved else {}
                metadata["direct_revalidation"] = {**direct, "status": "direct_revalidation_unavailable"}
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is None or row.type != TYPE or row.status != "running" or row.input_data != scope:
                raise ProviderAccessBlocked("public_research_receipt_unverified") from None
            row.output_data = metadata
            row.status = "failed"
        direct = metadata.get("direct_revalidation") or {}
        if direct.get("status") in {"verified_previous_sources", "verified_direct_sources", "structured_source_scanned"}:
            return _restore_direct(direct, reason, metadata.get("provider_trace"),
                                   metadata["searched_at"], reused=False)
        exc.direct_revalidation_status = direct.get("status")
        exc.structured_source_failure = direct.get("structured_source_failure")
        exc.alum_tender_coverage=direct.get("alum_tender_coverage",[])
        exc.remaining_url_count=direct.get("remaining_url_count")
        exc.direct_attempt_count=len(direct.get("attempts",[])) if isinstance(direct.get("attempts",[]),list) else None
        raise
    data = {**receipt, "signals": [s for s in receipt["signals"] if _public_signal(s)],
            "consulted_urls": sorted(receipt["consulted_urls"]),
            "searched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            **({"direct_revalidation": direct_first} if direct_first is not None else {})}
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
    structured = data.get("structured_sources", [])
    if (not isinstance(structured, list) or any(
            not isinstance(batch, dict) or batch.get("status") != "structured_source_scanned"
            or batch.get("source_url") != "https://www.bonim-beisrael.com/"
            or not isinstance(batch.get("candidates"), list)
            or not re.fullmatch(r"[0-9a-f]{64}", str(batch.get("source_sha256", "")))
            for batch in structured)):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    if (not isinstance(signals, list) or (not signals and not structured) or not isinstance(checks, dict)
            or not isinstance(consulted, list) or not consulted or not isinstance(lineage, dict)):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    for signal in signals:
        if not isinstance(signal, dict) or not _public_signal(signal):
            raise ProviderAccessBlocked("public_research_receipt_unverified")
        digest = hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        check, origin = checks.get(digest), lineage.get(digest)
        if (not isinstance(check, dict) or check.get("status") != "verified_current_page"
                or check.get("source_url") != signal.get("source_url") or signal.get("source_url") not in consulted
                or not isinstance(origin, dict) or not origin.get("source_receipt_id")
                or not (origin.get("origin_provider_response_id")
                        or (origin.get("origin_direct_url") == signal.get("source_url")
                            and re.fullmatch(r"[0-9a-f]{64}", str(origin.get("origin_page_sha256", "")))))):
            raise ProviderAccessBlocked("public_research_receipt_unverified")
    new_ids = data.get("new_source_digests", [])
    if (not isinstance(new_ids, list) or any(not isinstance(k, str) for k in new_ids)
            or len(new_ids) != len(set(new_ids))
            or any(k not in {_signal_digest(signal) for signal in signals}
                   or not lineage[k].get("origin_direct_url") for k in new_ids)
            or bool(new_ids) != (data.get("status") == "verified_direct_sources")):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    return {"signals": signals, "source_checks": checks, "consulted_urls": set(consulted),
            "search_calls": 0, "source_search_calls": 0, "reused": reused,
            "searched_at": searched_at, "provider_trace": trace,
            "method": ("direct_discovery" if data["status"] == "verified_direct_sources" else
                       "direct_structured_scan" if data["status"] == "structured_source_scanned" else "direct_revalidation"),
            "structured_sources": structured,
            "direct_scan_partial": data.get("direct_scan_partial", False),
            "remaining_url_count": data.get("remaining_url_count"),
            "discovery_blocked_reason": reason,
            "partial_tool_receipt": False, "direct_revalidation_status": data["status"],
            "direct_source_lineage": data.get("source_lineage", {}),
            "direct_discovery_digests": data.get("new_source_digests", []),
            "direct_attempts": data.get("attempts", []),
            "related_sources_for_permission_review":data.get("related_sources_for_permission_review",[]),
            "alum_tender_coverage":data.get("alum_tender_coverage",[])}


def _signal_digest(signal):
    return hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _source_identity(signal):
    return (signal["project_name"].casefold(), signal["city"].casefold(), signal["source_url"])


def _direct_checkpoint(areas, today, axis, attempts, links, source_focus=None):
    """Checkpoint only in the already claimed daily receipt, before I/O."""
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    ident, scope = _identity(areas, today, axis, source_focus=source_focus)
    with get_session() as session:
        row = session.get(TaskModel, ident)
        if row is not None and row.type == TYPE and row.status == "running" and row.input_data == scope:
            prior=(row.output_data or {}).get("direct_revalidation") or {}
            # Keep the already proved receipt during a continuation. A crash
            # still leaves the claim running and cannot authorize a replay.
            row.output_data = {**(row.output_data or {}), "direct_revalidation": {
                **prior, "status": prior.get("status") if prior.get("status") in _DIRECT_POSITIVE_STATES else "direct_revalidation_in_progress",
                "checkpoint_status":"direct_revalidation_in_progress", "attempts": list(attempts), "links": list(links)}}


def _extract_direct_signal(page, url, areas, today, axis):
    """Conservative extraction from explicit public text, never inferred fields.

    A listing or portfolio without a dated demand signal is not procurement.
    A current official professional business page may identify a referral
    candidate, not consent, a lead or a confirmed commercial need.
    """
    if not isinstance(page, dict) or not isinstance(page.get("text"), str):
        return None
    text = page["text"]
    headings = list(dict.fromkeys(page.get("headings") or []))
    name = headings[0] if len(headings) == 1 else ""
    # An official company introduction is also exact visible identity evidence
    # when the H1 is generic (e.g. "About"). Do not guess a name from a URL.
    if axis == "referral_partners" and not re.search(r'חברה|חברת|משרד|בע[״”"]מ|שותפות|studio|company|ltd|office|architects', str(name), re.I):
        intro = re.search(r"((?:חברת|משרד) [א-תA-Za-z0-9 ״”\-]{3,65}?)\s+(?:הינה|היא|נוסדה|מתמחה|פועלת|מספקת)", text)
        name = intro.group(1) if intro else ""

    if not isinstance(name, str) or not 5 <= len(name) <= 100 or name.casefold() in {
            "דף הבית", "אודותינו", "צור קשר", "פרויקטים", "home", "about us", "contact us"}:
        return None
    # Restrict to a single directly evidenced city and contiguous excerpt.
    start = text.casefold().find(name.casefold())
    if start < 0:
        return None
    excerpt = text[start:start + 1200].strip()
    # Keep only a verbatim prefix before personal contact details. Never
    # retain or redact/reconstruct hidden text to manufacture evidence.
    private = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:\+?972|0)[-\s]?\d(?:[-\s]?\d){7,9}", excerpt)
    if private:
        excerpt = excerpt[:private.start()].rstrip()
    from skills.bonim_public_map import service_area_keys, _city
    # Preserve the actually displayed place in evidence, while matching
    # configured aliases/regions using the same membership as the CSV feed.
    allowed = service_area_keys(areas)
    names = set(allowed.values()) | set(areas)
    names |= {"תל אביב", "מודיעין", "צור יגאל", "כוכב יאיר", "פתח תקוה", "שערי תקוה", "שהם", "הרצליה פיתוח", "מכבים רעות"}
    found = {}
    for label in sorted(names, key=len, reverse=True):
        key = _city(label)
        if key not in allowed:
            continue
        match = re.search(r"(?<![א-תA-Za-z])(?:[בלמו])?(" + re.escape(label) + r")(?![א-תA-Za-z])", excerpt, re.I)
        if match:
            found.setdefault(key, match.group(1))
    # A region label plus its documented member is not two distinct cities.
    region_keys = {_city(a) for a in areas if a in ("שומרון", "השרון", "גוש דן")}
    if len(found)>1 and any(k not in region_keys for k in found):
        found = {k:v for k,v in found.items() if k not in region_keys}
    if len(found) != 1:
        return None
    city = next(iter(found.values()))
    def first(pattern):
        match = re.search(pattern, excerpt, re.I)
        return match.group(0) if match else ""
    if axis == "referral_partners":
        stage = first(r"ניהול פרויקט(?:ים)?|פיקוח בנייה|אדריכלות|אדריכל(?:ים)?|עיצוב פנים|קבלן(?:י)? בנייה|project management|construction supervision|architects?|interior design")
        # Official company/project title, not a private person's name.
        if not stage or not re.search(r'חברה|חברת|משרד|בע[״”"]מ|שותפות|studio|company|ltd|office|architects', name, re.I):
            return None
        kind = "referral_partner"
        from skills.public_demand import public_demand_status
        if public_demand_status(excerpt, kind) != "active":
            return None
    else:
        if not re.search(r"פרויקט|מכרז|מגרש|project|tender|lot", name, re.I):
            return None
        from skills.public_demand import public_demand_status
        if public_demand_status(excerpt, "private_home") != "active":
            return None
        stage = first(r"שלב (?:השלד|שלד|הטיח|טיח|גמר|יסודות)|עבודות גמר|סוף שלד|אמצע שלד|תחילת שלד|מכרז פתוח|under construction|open tender")
        if not stage:
            return None
        if axis == "private_homes":
            if not first(r"בית פרטי|בתים פרטיים|בנייה פרטית|בית צמוד קרקע|וילה|private home|villa|detached house"):
                return None
            kind = "private_home"
        elif axis == "residential_buildings":
            if not first(r"מגורים|דירות|residential|apartments"):
                return None
            kind = "residential_project"
        else:
            return None
    def labelled_date(pattern):
        match = re.search(pattern + r"\s*[:：-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4})", excerpt, re.I)
        if not match:
            return ""
        raw = match.group(1)
        try:
            return (dt.date.fromisoformat(raw) if "-" in raw else
                    dt.datetime.strptime(raw.replace("/", "."), "%d.%m.%Y").date()).isoformat()
        except ValueError:
            return ""
    published = labelled_date(r"(?:פורסם(?: בתאריך)?|תאריך פרסום|published(?: on)?)")
    due = labelled_date(r"(?:מועד אחרון(?: להגשה)?|מועד הגשה|הגשת הצעות עד|הגשה עד|deadline)")
    if kind != "referral_partner" and not published:
        return None
    if published and (dt.date.fromisoformat(published) > today or (today - dt.date.fromisoformat(published)).days > 90):
        return None
    if due and dt.date.fromisoformat(due) <= today:
        return None
    if kind == "residential_project" and due and first(r"מכרז|בקשת הצעות|tender|rfq"):
        kind = "aluminum_rfq"
    route, contact = "", ""
    # Only a directly visible route on the same page, with the exact identity;
    # no personal recipient or guessed address.
    if re.search(r"פורטל ספקים|מאגר ספקים|עמוד רכש|הגשה באמצעות|vendor portal|procurement portal", excerpt[:500], re.I):
        route, contact = "vendor_portal", excerpt[:500]
    elif re.search(r"צור קשר|יצירת קשר|פנייה עסקית|contact|inquiry|enquiry", excerpt[:500], re.I):
        route, contact = "business_inquiry", excerpt[:500]
    signal = {"kind": kind, "project_name": name, "city": city, "project_stage": stage,
              "source_url": url, "published_date": published, "observed_date": today.isoformat(),
              "deadline": due if kind != "referral_partner" else "", "evidence_text": excerpt,
              "contact_page_url": url if route else "", "contact_route": route, "contact_evidence": contact}
    return signal if _public_signal(signal) else None


def revalidate_previous_sources(areas, today, axis, *, deadline, verify=None, discover=False, reader=None, source_focus=None):
    """Bounded continuation of the existing daily receipt, across local days.

    Historical-only callers retain their bounded slice. Live discovery uses
    the existing deadline and durable attempted identities instead of
    repeating the first three failed historical signals. No new paid request.
    """
    from sqlalchemy import select
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from zoneinfo import ZoneInfo
    from urllib.parse import urlsplit
    from engines.lead_acquisition_engine import public_opportunity_url
    from services.business_events.openai_responses import PUBLIC_RESEARCH_FIELDS, _verify_public_sources, _public_page_reader
    import time
    domains = configured_domains(axis)
    if source_focus is not None:
        if source_focus not in domains:
            return {"status": "direct_source_focus_not_configured"}
        domains = [source_focus]
    if not domains:
        return {"status": "direct_sources_not_configured"}
    if deadline - time.monotonic() <= 1:
        return {"status": "direct_revalidation_time_exhausted"}
    kinds = {"private_homes": {"private_home"},
             "residential_buildings": {"residential_project", "aluminum_rfq"},
             "referral_partners": {"referral_partner"}}
    def permitted(raw):
        try:
            url = public_opportunity_url(raw)
            host = urlsplit(url).hostname
            return url if host and any(host == d or host.endswith("." + d) for d in domains) else None
        except (ValueError, TypeError):
            return None
    from skills.bonim_public_map import _city, service_area_keys
    allowed_cities = service_area_keys(areas)
    candidates, history, hints, known, scopes = {}, {}, {}, {}, {}
    previous_structured = None
    current_id, current_scope = _identity(areas, today, axis, source_focus=source_focus)
    current_direct = {}
    with get_session() as session:
        current = session.get(TaskModel, current_id)
        if (current is not None and current.input_data == current_scope and current.type == TYPE
                and current.status == "running" and current.retry_count > 0
                and (current.output_data or {}).get("reason") in _DIRECT_CONTINUATION_REASONS):
            current_direct = (current.output_data or {}).get("direct_revalidation") or {}
    if not _resumable_direct(current_direct):
        current_direct = {}
    retained = None
    if current_direct.get("status") in _DIRECT_POSITIVE_STATES:
        retained = _restore_direct(current_direct,"public_research_direct_only",None,None,reused=True)
    # Resume exact same-day attempted identities and observed links first. A
    # failed or uncertain read does not become eligible again in this run.
    for item in current_direct.get("attempts", []):
        if isinstance(item,dict) and re.fullmatch(r"[0-9a-f]{64}",str(item.get("id",""))):
            history[item["id"]] = (today.isoformat(), item.get("status"))
    for hint in current_direct.get("links", []):
        if (isinstance(hint,dict) and permitted(hint.get("url")) and permitted(hint.get("parent"))
                and (not source_focus or urlsplit(hint["url"]).hostname == urlsplit(hint["parent"]).hostname)):
            hints.setdefault(hint["url"],hint["parent"])
    for days in range(0, 8):
        for candidate_axis in (axis, "all"):
            for revision in (PROMPT_REVISION, "three-revenue-channels-v3"):
                if days == 0 and candidate_axis == axis and revision == PROMPT_REVISION and not source_focus:
                    continue
                ident, scope = _identity(areas, today - dt.timedelta(days=days), candidate_axis, revision)
                scopes[ident] = scope
                if source_focus and candidate_axis == axis:
                    ident, scope = _identity(areas, today - dt.timedelta(days=days), axis, revision, source_focus=source_focus)
                    if days or revision != PROMPT_REVISION:
                        scopes[ident] = scope
    with get_session() as session:
        rows = session.execute(select(TaskModel).where(
            TaskModel.id.in_(tuple(scopes)), TaskModel.type == TYPE,
            TaskModel.status.in_(("done", "failed", "running")))).scalars().all()
        receipts = {row.id: row for row in rows}
        for ident, scope in scopes.items():
            row = receipts.get(ident)
            if row is None or row.input_data != scope:
                continue
            data = row.output_data or {}
            direct = data.get("direct_revalidation") or {}
            if scope["axis"] == axis and previous_structured is None:
                for batch in direct.get("structured_sources", []):
                    if batch.get("status") == "structured_source_scanned":
                        previous_structured = batch
                        break
            # Only exact axis/scope attempts affect the cursor, including a
            # pre-I/O checkpoint left by an interrupted process.
            if scope["axis"] == axis:
                for item in direct.get("attempts", []):
                    if isinstance(item, dict) and re.fullmatch(r"[0-9a-f]{64}", str(item.get("id", ""))):
                        history.setdefault(item["id"], (scope["day"], item.get("status")))
                for hint in direct.get("links", []):
                    if (isinstance(hint, dict) and permitted(hint.get("url")) and permitted(hint.get("parent"))
                            and urlsplit(hint["url"]).hostname == urlsplit(hint["parent"]).hostname):
                        hints.setdefault(hint["url"], hint["parent"])
            try:
                if row.status == "done":
                    prior = _restore(data)
                elif direct.get("status") in {"verified_previous_sources", "verified_direct_sources", "structured_source_scanned"}:
                    prior = _restore_direct(direct, data.get("reason"), data.get("provider_trace"), data.get("searched_at"), reused=True)
                else:
                    continue
            except ProviderAccessBlocked:
                continue
            for raw in prior["signals"]:
                if (not isinstance(raw, dict) or set(raw) != set(PUBLIC_RESEARCH_FIELDS)
                        or any(not isinstance(value, str) for value in raw.values())
                        or raw["kind"] not in kinds[axis] or _city(raw["city"]) not in allowed_cities or not _public_signal(raw)):
                    continue
                url = permitted(raw["source_url"])
                if not url or url not in prior["consulted_urls"]:
                    continue
                try:
                    published = dt.date.fromisoformat(raw["published_date"]) if raw["published_date"] else None
                    if (published is None and raw["kind"] != "referral_partner"
                            or published is not None and (published > today or (today - published).days > 90)
                            or raw["deadline"] and dt.date.fromisoformat(raw["deadline"]) <= today):
                        continue
                    identity = _source_identity(raw)
                    known.setdefault(identity,material_evidence_signature(raw))
                    sig_id = _signal_digest({"identity": identity, "material": material_evidence_signature(raw)})
                    if prior.get("method") in {"direct_revalidation", "direct_discovery", "direct_structured_scan"}:
                        origin = prior["direct_source_lineage"].get(_signal_digest(raw))
                    else:
                        origin = {"source_receipt_id": ident, "source_day": scope["day"],
                                  "origin_provider_response_id": prior["provider_trace"]["provider_response_id"]}
                    if not origin:
                        continue
                    candidate = {**raw, "source_url": url, "observed_date": today.isoformat()}
                    urls = {url}
                    if raw["contact_page_url"] in prior["consulted_urls"] and permitted(raw["contact_page_url"]):
                        urls.add(raw["contact_page_url"])
                    candidates.setdefault(sig_id, (candidate, urls, origin))
                except (ValueError, TypeError):
                    continue
    attempts = [{"id": item["id"], "status": item.get("status")} for item in current_direct.get("attempts", [])
                if isinstance(item,dict) and item.get("id") in history]
    links = [{"url":url,"parent":parent} for url,parent in hints.items()] if current_direct else []
    validated, lineage, checks, consulted, new_digests = [], {}, {}, set(), []
    if retained:
        # Exact receipt scope already binds the local day and allowlist.
        # Still verify date and URL for each retained signal before restoring.
        for signal in retained["signals"]:
            d=_signal_digest(signal); check=retained["source_checks"][d]
            try:
                stamp=dt.datetime.fromisoformat(check.get("checked_at", ""))
                if stamp.tzinfo is None or stamp.astimezone(ZoneInfo("Asia/Jerusalem")).date()!=today or not permitted(signal["source_url"]):
                    raise ValueError("retained_current_source_unverified")
            except (ValueError,TypeError):
                raise ProviderAccessBlocked("public_research_receipt_unverified") from None
            validated.append(signal);lineage[d]=retained["direct_source_lineage"][d];checks[d]=check
            if d in retained["direct_discovery_digests"]:
                new_digests.append(d)
            known[_source_identity(signal)]=material_evidence_signature(signal)
        consulted.update(retained["consulted_urls"])
    ident, _ = _identity(areas, today, axis, source_focus=source_focus)
    # Reserve direct discovery capacity only for configured domains (the
    # public reader rejects private DNS); old callers can use revalidation only.
    social = ("facebook.com", "instagram.com", "linkedin.com", "whatsapp.com")
    direct_domains = [d for d in domains if not any(d == host or d.endswith("." + host) for host in social)]
    roots = [url for d in direct_domains if (url := permitted("https://" + d + "/"))]
    roots += [url for d in direct_domains if not d.startswith("www.")
              and (url := permitted("https://www." + d + "/"))]
    direct_slot = discover and bool(roots)
    def rank(key):
        return history.get(key, ("", ""))[0]
    def eligible(key):
        last, state = history.get(key, ("", ""))
        # Failed/uncertain evidence is not tried again on the immediately
        # following day unless its material identity changes.
        if current_direct and last == today.isoformat():
            return False
        return bool(source_focus) or not last or (today - dt.date.fromisoformat(last)).days > (1 if state != "verified" else 0)
    def checkpoint(key, status):
        if attempts and attempts[-1]["id"] == key:
            attempts[-1] = {"id": key, "status": status}
        else:
            attempts.append({"id": key, "status": status})
        _direct_checkpoint(areas, today, axis, attempts, links, source_focus)
    shared_reader = reader or (_public_page_reader(domains, deadline) if discover else None)
    structured = list(retained.get("structured_sources",[])) if retained else []
    if any(b.get("observed_date")!=today.isoformat() for b in structured):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    structured_failure = current_direct.get("structured_source_failure")
    from skills.bonim_public_map import ROOT, scan
    if (discover and axis == "private_homes" and permitted(ROOT) and shared_reader is not None
            and hasattr(shared_reader, "bonim_feed") and not structured_failure and not structured):
        try:
            page = shared_reader(ROOT)
            feed = page.get("public_map_feed") if page else None
            raw = shared_reader.bonim_feed(feed) if feed else None
            if raw is None:
                structured_failure = "public_map_feed_unavailable"
            else:
                batch=scan(raw, feed, areas, today, previous_structured)
                if source_focus:
                    batch["candidates"]=[r for r in batch["candidates"] if r.get("material_changed")]
                structured.append(batch)
                consulted.update((ROOT, feed))
        except (ValueError, TypeError, OSError):
            structured_failure = "public_map_feed_invalid"
    def validate(signal, urls, origin, new=False, actual_reader=None, *, fresh_extraction=False):
        result = ((verify or _verify_public_sources)([signal], urls, domains, deadline, reader=actual_reader)
                  if actual_reader is not None and verify is None
                  else (verify or _verify_public_sources)([signal], urls, domains, deadline))
        digest = _signal_digest(signal)
        check = result.get(digest, {})
        try:
            checked = dt.datetime.fromisoformat(check.get("checked_at", ""))
            current = checked.tzinfo is not None and checked.astimezone(ZoneInfo("Asia/Jerusalem")).date() == today
        except (ValueError, TypeError):
            current = False
        if check.get("status") != "verified_current_page" or check.get("source_url") != signal["source_url"] or not current:
            return False
        if source_focus and not new:
            return False
        duplicate = next((idx for idx, old in enumerate(validated)
                          if _source_identity(old) == _source_identity(signal)), None)
        if duplicate is not None:
            old = validated[duplicate]
            # Historical evidence can still appear verbatim inside a page with
            # new terms appended. If the exact fresh extraction is materially
            # different, it supersedes the older excerpt; otherwise the first
            # historical validation would mask current terms and reuse stale QA.
            if not fresh_extraction or material_evidence_signature(old) == material_evidence_signature(signal):
                return False
            old_digest = _signal_digest(old)
            validated[duplicate] = signal
            lineage.pop(old_digest, None)
            checks.pop(old_digest, None)
            if old_digest in new_digests:
                new_digests.remove(old_digest)
        else:
            validated.append(signal)
        lineage[digest] = origin
        checks[digest] = check
        consulted.update(urls)
        if new:
            new_digests.append(digest)
        return True

    # Untried material comes first, then the oldest eligible attempt. Stable
    # sort preserves original receipt order rather than randomizing results.
    history_deadline = (time.monotonic() + (deadline - time.monotonic()) / 2 if direct_slot else deadline)
    for key in sorted(candidates, key=rank):
        if (not direct_slot and len(attempts) >= 3) or history_deadline - time.monotonic() <= 1:
            break
        if not eligible(key):
            continue
        signal, urls, origin = candidates[key]
        if any(_source_identity(s)==_source_identity(signal) for s in validated):
            continue
        checkpoint(key, "attempted")
        ok = validate(signal, urls, origin, actual_reader=shared_reader)
        checkpoint(key, "verified" if ok else "unverified")

    direct_read = bool(validated or structured) or any(a["status"] == "no_qualified_direct_evidence" for a in attempts)
    related_sources = set(current_direct.get("related_sources_for_permission_review", []))
    alum_coverage=list(current_direct.get("alum_tender_coverage", []))
    if direct_slot and deadline - time.monotonic() > 1:
        # Only roots from the exact approved allowlist and same-host URLs
        # observed on those pages previously; no broad scraping or new host.
        options = [url for url in dict.fromkeys([*hints, *roots, *(c[0]["source_url"] for c in candidates.values())])
                   if not any(urlsplit(url).hostname == host or urlsplit(url).hostname.endswith("." + host) for host in social)]
        def url_key(url):
            return _signal_digest({"direct_url": url})
        from collections import Counter
        verified_yield = Counter(urlsplit(key[2]).hostname for key in known)
        options = sorted(options, key=lambda url: (rank(url_key(url)), -verified_yield[urlsplit(url).hostname], url not in hints))
        visited = set()
        for url in options:
            if deadline - time.monotonic() <= 1:
                break
            if url in visited:
                continue
            visited.add(url)
            key = url_key(url)
            if not eligible(key):
                continue
            checkpoint(key, "attempted")
            page = shared_reader(url)
            if not page:
                checkpoint(key, "unavailable")
                continue
            direct_read = True
            related_sources.update(d for d in page.get("related_source_domains",[]) if isinstance(d,str) and re.fullmatch(r"[a-z0-9.-]+",d))
            alum_cards=page.get("alum_tender_cards")
            if isinstance(alum_cards,list):
                eligible_cards=set()
                counts={"listed_cards":len(alum_cards),"outside_areas":0,"outside_scope":0,"deadline_expired_or_unverified":0,"eligible_detail_review":0}
                for card in alum_cards:
                    if _city(card.get("city","")) not in allowed_cities:
                        counts["outside_areas"]+=1;continue
                    match=re.fullmatch(r"הגשה עד\s+(\d{1,2}\.\d{1,2}\.\d{4})",card.get("deadline_text",""))
                    try:
                        due=dt.datetime.strptime(match.group(1),"%d.%m.%Y").date()
                    except (AttributeError,ValueError):
                        counts["deadline_expired_or_unverified"]+=1;continue
                    if due<=today or not re.search(r"נותרו",card.get("remaining","")):
                        counts["deadline_expired_or_unverified"]+=1;continue
                    text=" ".join(card.get(k,"") for k in ("title","description","issuer_scope"))
                    if axis!="residential_buildings" or not (re.search(r"מגורים|דירות",text) and re.search(r"אלומיניום",text) and re.search(r"חלונ|תריס|ויטרינ|דלת",text)):
                        counts["outside_scope"]+=1;continue
                    if permitted(card.get("url")):
                        eligible_cards.add(card["url"]);counts["eligible_detail_review"]+=1
                alum_coverage.append({"source":url,"counts":counts,"status":"listed_cards_screened_not_official_rfq",
                                      "official_documents_verified":False})
            else:
                eligible_cards=None
            for link, label in page.get("links", []):
                if eligible_cards is not None and re.search(r"/aluminum-tenders/tender-[a-f0-9]+$",link) and link not in eligible_cards:
                    continue
                if (permitted(link) and (not source_focus or urlsplit(link).hostname == urlsplit(url).hostname)
                        and re.search(r"מכרז|רכש|ספק|פרויקט|בניי|אדריכל|פיקוח|שותפ|tender|vendor|project|architect|construction" +
                                      (r"|אודות|שירותים|about|services" if axis == "referral_partners" else ""), label, re.I)):
                    hint = {"url": link, "parent": url}
                    if hint not in links:
                        links.append(hint)
                    if link not in options:
                        options.append(link)
            signal = _extract_direct_signal(page, url, areas, today, axis)
            ok = False
            if signal:
                origin = {"source_receipt_id": ident, "source_day": today.isoformat(),
                          "origin_direct_url": url, "origin_page_sha256": hashlib.sha256(page["text"].encode()).hexdigest()}
                ok = validate(signal, {url}, origin, new=material_evidence_signature(signal) != known.get(_source_identity(signal)),
                              actual_reader=shared_reader, fresh_extraction=True)
            checkpoint(key, "verified" if ok else "no_qualified_direct_evidence")
        remaining_urls = [url for url in options if url not in visited and eligible(url_key(url))]
    else:
        remaining_urls = [url for url in dict.fromkeys([*hints,*roots])
                          if eligible(_signal_digest({"direct_url": url}))] if direct_slot else []
    status = ("verified_direct_sources" if new_digests else "verified_previous_sources" if validated
              else "structured_source_scanned" if structured
              else "previous_sources_not_currently_verified" if candidates
              else "direct_sources_no_qualified_evidence" if direct_read
              else "direct_sources_unavailable" if direct_slot else "no_previous_source_evidence")
    unavailable = any(a["status"] in {"unavailable", "attempted"} for a in attempts)
    partial = bool(remaining_urls or unavailable)
    if not validated and not structured and (direct_read or remaining_urls):
        if source_focus:
            status="focused_scan_partial" if partial else "focused_no_new_material_evidence"
        else:
            status="direct_scan_partial_no_qualified" if partial else "direct_sources_checked_no_qualified"
    result = {"status": status}
    if discover:
        result["remaining_url_count"] = len(remaining_urls)
    if partial and discover:
        result["direct_scan_partial"] = True
    if related_sources:
        result["related_sources_for_permission_review"] = sorted(related_sources)
    if alum_coverage:
        result["alum_tender_coverage"]=alum_coverage
    if attempts or links:
        result.update(attempts=attempts, links=links)
    if structured_failure:
        result["structured_source_failure"] = structured_failure
    if structured:
        result["structured_sources"] = structured
    if validated or structured:
        result.update(signals=validated, consulted_urls=sorted(consulted), source_checks=checks,
                      source_lineage=lineage, previous_signals_checked=sum(a["id"] in candidates for a in attempts),
                      new_discovery=bool(new_digests), new_source_digests=new_digests)
    return result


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


def fair_axis_order(areas, today, rotated, *, same_day=False):
    """Use exact existing receipt claims, not a second scheduler or queue.

    An axis skipped due to exhausted wall time has no claim. Prefer the
    oldest attempt (including failed/in-flight) on subsequent permitted
    business days. Today’s claimed receipts remain reusable.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    last = {axis: 8 for axis in rotated}
    current = {axis:0 for axis in rotated}
    with get_session() as db:
        if same_day:
            # If a prior bounded pass never reached an axis, give it the
            # first window instead of repeatedly starting on yesterday's tie.
            for axis in rotated:
                ident, scope = _identity(areas, today, axis)
                row = db.get(TaskModel, ident)
                if row is not None and row.type == TYPE and row.input_data == scope:
                    data = row.output_data or {}
                    direct = data.get("direct_revalidation") or {}
                    if row.status == "running" or row.status == "done" or direct.get("attempts") or direct.get("structured_sources"):
                        current[axis] = 1 if _resumable_direct(direct) else 2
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
                            and not (data.get("direct_revalidation") or {}).get("attempts")
                            and data.get("reason") in {"openai_pilot_lifetime_limit",
                                "openai_plan_access_pending", "openai_pilot_model_not_allowed",
                                "openai_pilot_durable_budget_unavailable",
                                "openai_pilot_budget_ledger_unverified", "openai_provider_not_configured",
                                "openai_research_not_enabled", "public_research_domains_not_configured",
                                "public_research_time_budget_exhausted", "public_research_direct_only"}):
                        continue
                    last[axis] = days
    return tuple(sorted(rotated, key=lambda axis: (current[axis],-last[axis])))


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
    patterns = {
        "private_homes": r"בתים פרטיי?ם|בתיים פרטיים|בית פרטי|וילות|וילה|בניי?ה פרטית|בתים צמודי קרקע",
        "residential_buildings": r"בניינים|בנינים|בנייני|בניני|בניין|בנין|בניי?ה רוויה|קבלן אלומיניום לבניין",
        "referral_partners": r"שותפי[יי]? הפני[הו]|שותף הפניה|מפקח(?:ים|י) |מפקחים|אדריכל(?:ים|ות)|מעצבים|חברות ניהול פרויקטים",
    }
    matches = []
    for axis, pattern in patterns.items():
        for match in re.finditer(pattern, q):
            preceding = q[max(0,match.start()-12):match.start()]
            if re.search(r"(?:לא|בלי|ללא)\s*$", preceding):
                continue
            matches.append(axis)
            break
    return matches[0] if len(matches) == 1 else "all"
