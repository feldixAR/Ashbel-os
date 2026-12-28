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
PROMPT_REVISION = "three-revenue-channels-v1"


def _identity(areas, today):
    domains = sorted({d.strip().lower() for d in os.getenv(
        "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "").split(",") if d.strip()})
    payload = {"areas": sorted(set(areas)), "domains": domains,
               "day": today.isoformat(), "revision": PROMPT_REVISION,
               "model": os.getenv("ASHBEL_OPENAI_SPECIALIST_MODEL", "").strip()}
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, TYPE + ":" + digest)), payload


def _public_signal(signal):
    # Do not retain private names/contacts from a provider result which violates
    # the public-only search contract. The live source screening remains stricter.
    return not re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:\+?972|0)[-\s]?\d(?:[-\s]?\d){7,9}",
                         " ".join(str(value) for value in signal.values()))


def _restore(data):
    if not isinstance(data, dict) or not isinstance(data.get("signals"), list):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    if (not isinstance(data.get("consulted_urls"), list) or not data.get("consulted_urls")
            or not (data.get("provider_trace") or {}).get("provider_response_id")):
        raise ProviderAccessBlocked("public_research_receipt_unverified")
    return {**data, "consulted_urls": set(data["consulted_urls"]), "reused": True,
            "source_search_calls": data.get("search_calls", 0), "search_calls": 0}


def research_once(areas, today, fetch):
    """Return one current-scope receipt or obtain it once, then reuse without billing.

    Exact area/domain/model/prompt/day matches are reusable. The next local day
    permits fresh research so new opportunities can appear. An uncertain
    in-flight or failed search is not retried automatically under the pilot.
    """
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from sqlalchemy.exc import IntegrityError
    ident, scope = _identity(areas, today)
    try:
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is not None:
                if row.type != TYPE or row.input_data != scope:
                    raise ProviderAccessBlocked("public_research_receipt_unverified")
                if row.status == "done":
                    return _restore(row.output_data)
                raise ProviderAccessBlocked("public_research_already_attempted_current_scope")
            session.add(TaskModel(id=ident, type=TYPE, action="public_research",
                                  input_data=scope, status="running", max_retries=0))
    except IntegrityError:
        # Another worker claimed before this transaction committed. Do not bill.
        with get_session() as session:
            row = session.get(TaskModel, ident)
            if row is not None and row.type == TYPE and row.input_data == scope and row.status == "done":
                return _restore(row.output_data)
        raise ProviderAccessBlocked("public_research_already_attempted_current_scope") from None
    receipt = fetch()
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
