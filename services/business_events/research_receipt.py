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
        # Replay the sanitized diagnostics, not the billable provider request.
        data = row.output_data
        if (isinstance(data, dict) and isinstance(data.get("provider_trace"), dict)
                and isinstance(data.get("reason"), str)
                and re.fullmatch(r"openai_research_[a-z_]{1,70}", data["reason"])):
            from services.business_events.openai_responses import ProviderResponseError
            error = ProviderResponseError(data["provider_trace"], data["reason"])
            error.receipt_reused = True
            raise error
    raise ProviderAccessBlocked("public_research_already_attempted_current_scope")


def research_once(areas, today, fetch, *, axis="all", can_fetch=None):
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
    except ProviderResponseError as exc:
        # The failed provider response has already cost (or reserved) money.
        # Record bounded receipt metadata only; never persist model prose or
        # external page/query content, and never retry the claimed scope.
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is None or row.type != TYPE or row.status != "running" or row.input_data != scope:
                raise ProviderAccessBlocked("public_research_receipt_unverified") from None
            row.output_data = {"reason": exc.reason, "provider_trace": exc.trace,
                               "searched_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            row.status = "failed"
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
