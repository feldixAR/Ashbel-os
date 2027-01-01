"""
engines/lead_acquisition_engine.py — Lead Acquisition Engine
Phase 12: Lead Acquisition OS

Orchestrating engine: business goal → source discovery → lead intel
→ outreach intel → work queue → CRM push → event publish.

Entry points:
  run_acquisition(goal, signals, session) -> AcquisitionResult
  process_inbound(lead_data, session)     -> str (lead_id)
  run_website_analysis(url, html)         -> WebsiteAnalysisResult
"""

from __future__ import annotations
import logging
import datetime
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)


# ── Result contracts ──────────────────────────────────────────────────────────

@dataclass
class AcquisitionResult:
    goal:               str
    total_discovered:   int
    new_leads:          int
    duplicates:         int
    work_queue:         list[dict]        = field(default_factory=list)
    discovery_plan:     dict              = field(default_factory=dict)
    session_id:         str               = ""
    errors:             list[str]         = field(default_factory=list)
    recommended_source: str | None        = None


@dataclass
class WebsiteAnalysisResult:
    url:               str
    audit_score:       int | None
    lead_capture_score: int | None
    top_recommendations: list[str] = field(default_factory=list)
    content_gaps:      list[dict]  = field(default_factory=list)
    priority_plan:     list[dict]  = field(default_factory=list)
    seo:               dict        = field(default_factory=dict)
    evidence:          dict        = field(default_factory=dict)


# ── Main entry points ──────────────────────────────────────────────────────────

def run_acquisition(
    goal: str,
    signals: list[dict[str, Any]] | None = None,
    session: Any = None,   # kept for API compat; repo manages own sessions
    business_profile: dict[str, Any] | None = None,
) -> AcquisitionResult:
    """
    Full pipeline: goal → plan → normalize → dedup → enrich → score → rank
    → outreach intel → work queue → CRM push → events.

    signals: list of raw dict signals (from scraper/manual/import).
             If empty, returns the discovery plan with no candidates.
    """
    from skills.source_discovery    import discover_sources, explain_source_strategy
    from skills.lead_intelligence   import (
        extract_candidates, deduplicate, enrich, score_lead, rank_leads, explain_fit
    )
    from skills.outreach_intelligence import choose_action, draft_first_contact, draft_inbound_response
    from skills.workflow_skills      import build_work_queue, push_to_crm
    from skills.israeli_context      import geo_fit as compute_geo_fit
    from events.event_bus            import event_bus
    import events.event_types        as ET

    session_id = _session_id()
    errors: list[str] = []

    # Learning: get best source recommendation for this goal type
    recommended_source: str | None = None
    try:
        from skills.learning_skills import get_best_source
        _goal_key = goal.lower().replace(" ", "_")[:30]
        recommended_source = get_best_source(_goal_key)
        if recommended_source:
            log.info(f"[Acquisition] learning recommends source: {recommended_source} for goal: {goal}")
    except Exception:
        pass

    # 1. Discovery plan (always)
    plan = discover_sources(goal, business_profile)

    # 2. Normalize + dedup raw signals
    raw_signals = signals or []
    candidates = extract_candidates(raw_signals)

    existing: list[dict] = []
    if candidates:
        try:
            from services.storage.repositories.lead_repo import LeadRepository
            repo = LeadRepository()
            existing = [
                {"id": l.id, "phone": l.phone or "", "email": l.email or "",
                 "name": l.name, "company": l.company or ""}
                for l in repo.list_all(limit=500)
            ]
        except Exception as e:
            errors.append(f"existing-load: {e}")

    dedup = deduplicate(candidates, existing)

    # 3. Enrich + score + rank
    scored: list[Any] = []
    for norm in dedup.new_leads:
        try:
            enriched = enrich(norm)
            sc = score_lead(enriched)
            scored.append(sc)
        except Exception as e:
            errors.append(f"score: {e}")

    ranked = rank_leads(scored)

    # 4. Outreach intel per lead
    leads_for_queue: list[dict] = []
    for sl in ranked:
        lead_d = _scored_to_dict(sl)
        try:
            action_choice = choose_action(lead_d)
            if action_choice.action != "wait":
                draft = (draft_inbound_response(lead_d, lead_d.get("notes") or "")
                         if lead_d.get("is_inbound")
                         else draft_first_contact(lead_d, business_profile))
                lead_d["outreach_action"] = action_choice.action
                lead_d["outreach_draft"]  = draft.body
                lead_d["channel"]         = action_choice.channel
            else:
                lead_d["outreach_action"] = "wait"
        except Exception as e:
            errors.append(f"outreach: {e}")
        lead_d["discovery_session_id"] = session_id
        lead_d.update(_proposal_fields({**sl.lead.raw, **lead_d}))
        leads_for_queue.append(lead_d)

    # 5. Build work queue
    queue = build_work_queue(leads_for_queue)

    # 6. CRM push + events
    for lead_d in leads_for_queue:
        try:
            lead_id = push_to_crm(lead_d)
            lead_d["id"] = lead_id
            event_bus.publish(
                ET.LEAD_DISCOVERED,
                payload={"lead_id": lead_id, "session_id": session_id,
                         "source_type": lead_d.get("source_type"), "score": lead_d.get("score")},
            )
        except Exception as e:
            errors.append(f"crm: {e}")

    # Learning: record source outcomes for future recommendations
    try:
        from skills.learning_skills import record_source_outcome
        src_map: dict[str, list] = {}
        for ld in leads_for_queue:
            st = ld.get("source_type") or "unknown"
            src_map.setdefault(st, []).append(ld)
        for st, leads_list in src_map.items():
            found     = len(leads_list)
            qualified = sum(1 for l in leads_list if l.get("score", 0) >= 60)
            record_source_outcome(source_type=st, goal_type=_goal_key,
                                  leads_found=found, leads_qualified=qualified)
    except Exception:
        pass

    # 7. Persist discovery session
    _save_discovery_session(session_id, goal, plan, len(leads_for_queue))

    return AcquisitionResult(
        goal=goal,
        total_discovered=len(candidates),
        new_leads=len(dedup.new_leads),
        duplicates=len(dedup.duplicates),
        work_queue=[_work_item_to_dict(i) for i in queue.items],
        discovery_plan=_plan_to_dict(plan),
        session_id=session_id,
        errors=errors,
        recommended_source=recommended_source,
    )


def screen_existing_prospects(records, areas=()):
    """Rank actual recorded needs before the historical CRM heat label.

    Qualification is an internal screening state, not verification of demand,
    profit, agreement or authorization. Preserve the canonical rows untouched.
    """
    import re
    import unicodedata
    from skills.lead_intelligence import enrich, normalize, score_lead
    from services.integrations.business_source import contact_permission_state, _due_date

    def city_key(value):
        return " ".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()

    selected_areas = {city_key(area) for area in areas if city_key(area)}
    today = datetime.datetime.now(datetime.timezone.utc).date()
    candidates, assessments = [], []
    counts = {"qualified": 0, "needs_review": 0, "blocked": 0}
    for record in records:
        if selected_areas and city_key(record.get("city")) not in selected_areas:
            continue
        if record.get("status") not in {"חדש", "מעקב", "בטיפול"}:
            continue
        work = str(record.get("work_type") or "")
        need = str(record.get("recorded_need") or "")
        history = str(record.get("source_history") or "")
        stage = str(record.get("stage") or "")
        permission = contact_permission_state(record.get("contact_permission"), record.get("status"),
                                              record.get("source_verification_status"))
        relevant = bool(re.search(r"חלונ|ויטרינ|תריס|דלת.{0,10}אלומיניום|אלומיניום", work + " " + need))
        requested = bool(re.search(r"בקשת|מבקש|ביקש|מעוניי|צריך|הצעת מחיר|הצעות מחיר|מפרט|דרוש", need))
        incompatible = bool(re.search(r"קירות מסך בלבד|חשמל|ריצוף|פרגול.{0,10}בלבד", work) and not relevant)
        closed_history = bool(re.search(r"סגר(?:ו|ה)? (?:אצל|עם) (?:אחר|מתחרה|קבלן)|לא מעוניי.{0,12}(?:באלומיניום|בפנייה)|אין לפנות", history))
        # Dates and prior contact affect ordering; absence stays unknown.
        date_values = [_due_date(str(record.get(k) or ""), today)
                       for k in ("recorded_last_contact","source_published_date")]
        last = max((d for d in date_values if d and d <= today), default=None)
        age = (today - last).days if last else None
        stale = age is not None and age > 90
        if permission == "blocked" or closed_history or incompatible:
            state = "blocked"
            reason = "הרשאה בוטלה או היסטוריית סגירה" if permission == "blocked" or closed_history else "סוג עבודה מחוץ למיקוד"
        elif relevant and requested and not stale:
            state, reason = "qualified", "צורך מוצר מתועד בבקשה; עדיין נדרשים אימות עדכניות ומפרט"
        else:
            state, reason = "needs_review", ("הצורך או העדכניות אינם מאומתים" if relevant else "לא תועד צורך בליבת האלומיניום")
        counts[state] += 1
        assessments.append({"id": record["id"], "qualification": state, "reason": reason})
        if state == "blocked":
            continue
        signal = normalize({"name": record["name"], "city": record["city"], "project_stage": stage,
                            "work_type": work, "source_type": "existing_crm"})
        score = score_lead(enrich(signal), use_learning=False).score
        ranked = {**record, "qualification": state, "qualification_reason": reason,
                  "contact_gate": permission, "demand_verified": False, "profit_verified": False}
        candidates.append((ranked, (state != "qualified", not relevant, not requested, stale,
                           permission != "actionable", -score, age if age is not None else 9999,
                           record.get("relevance") != "חם", record["id"])))
    candidates.sort(key=lambda pair: pair[1])
    selected, seen_aliases = [], set()
    for record, _ in candidates:
        alias_ids = frozenset(a["id"] for a in record.get("contact_aliases", []))
        if alias_ids and alias_ids in seen_aliases:
            continue
        if alias_ids:
            seen_aliases.add(alias_ids)
        selected.append(record)
        if len(selected) == 3:
            break
    return {"records_read": len(records), "eligible": len(candidates),
            "qualification_counts": counts, "screening_assessments": assessments,
            "candidates": selected, "external_search": False, "outreach_authorized": False}



def public_opportunity_areas(areas):
    """Bound explicit areas; no free-form customer or CRM data in research queries."""
    import re
    if (not isinstance(areas, list) or not 1 <= len(areas) <= 18
            or any(not isinstance(a, str) or not re.fullmatch(
                r"[א-תA-Za-z][א-תA-Za-z \-]{1,39}", a.strip()) for a in areas)):
        raise ValueError("invalid_research_areas")
    return list(dict.fromkeys(a.strip() for a in areas))


def public_opportunity_url(value):
    """Normalize a public HTTPS citation, never fetch it or transmit credentials."""
    import re
    from urllib.parse import urlsplit, urlunsplit
    if not isinstance(value, str) or len(value) > 500 or any(c.isspace() for c in value):
        raise ValueError("invalid_source_url")
    u = urlsplit(value)
    host = u.hostname or ""
    if (u.scheme != "https" or u.username or u.password or u.port
            or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
            or not re.search(r"[a-z]{2,}$", host) or u.query or u.fragment):
        raise ValueError("invalid_source_url")
    return urlunsplit(("https", host, u.path.rstrip("/") or "/", "", ""))


def review_public_opportunities(context, signals, areas, *, today=None, consulted_urls=None, axis="all", source_checks=None, structured_sources=()):
    """Bounded evidence screening against the canonical CRM, strictly read-only.

    A provided excerpt or provider consultation is NOT independent confirmation
    of a live RFQ. Never create local leads, call a model, or send messages here.
    """
    import re
    import hashlib
    import json
    import unicodedata
    from zoneinfo import ZoneInfo
    from skills.lead_intelligence import normalize, enrich, score_lead
    from skills.outreach_intelligence import draft_project_interest, recommend_public_contact_route

    today = today or datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    areas = public_opportunity_areas(areas)
    spec = context.get("governing_spec") or {}
    records = context.get("prospect_records")
    if (context.get("health") != "read_ok"
            or context.get("source_freshness") != "verified_same_version"
            or not context.get("source_coverage") or not context.get("snapshot_sha256")
            or spec.get("health") != "read_ok" or not spec.get("revision")
            or not isinstance(records, list)
            or context.get("lead_review", {}).get("identified_records") != len(records)
            or any(not isinstance(row, dict) or not row.get("id") or not row.get("name") for row in records)):
        return {"status": "blocked", "reason": "canonical_crm_or_policy_unverified",
                "outreach_authorized": False, "crm_written": False, "sent_outreach": False}

    if not isinstance(signals, list):
        raise ValueError("invalid_research_batch")
    # Keep the provider/unverified input guard; direct source verified rows
    # are governed by the actual read deadline, not an arbitrary count.
    if sum(not isinstance(v, dict) or (source_checks or {}).get(
            hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest(), {}).get("status")
            != "verified_current_page" for v in signals) > 10:
        raise ValueError("invalid_research_batch")

    def key(value):
        return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())

    def date(value):
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("invalid_source_date")
        return datetime.date.fromisoformat(value)

    def field(signal, name, maximum):
        value = signal.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError("invalid_" + name)
        return " ".join(value.split())

    allowed = {key(a) for a in areas}
    # A URL may describe an entire development, not a single opportunity.
    # Only explicitly evidenced, distinct single-lot identities may bypass
    # a shared URL; ambiguous or conflicting names remain blocked for review.
    def lot(value):
        matches = set(re.findall(r"(?:מגרש|\blot)\s*[-:#]?\s*([0-9]{1,8})(?![0-9A-Za-z+])",
                                 unicodedata.normalize("NFKC", value).casefold()))
        return next(iter(matches)) if len(matches) == 1 else None

    known_names = {}
    known_urls = {}
    for row in records:
        known_names.setdefault((key(row["name"]), key(str(row.get("city") or ""))), []).append(row)
    for row in records:
        try:
            url = public_opportunity_url(row.get("source_url"))
        except (TypeError, ValueError):
            continue
        known_urls.setdefault(url, []).append((lot(row["name"]), key(str(row.get("city") or "")), row))

    def url_conflict(identities, candidate_lot, candidate_city):
        # Missing identity for either record cannot establish distinctness.
        return any(not old_lot or not candidate_lot or old_lot == candidate_lot
                   or not old_city or old_city != candidate_city
                   for old_lot, old_city in identities)

    seen, seen_urls, qualified, rejected = set(), {}, [], []
    for index, signal in enumerate(signals):
        try:
            if not isinstance(signal, dict):
                raise ValueError("invalid_signal")
            url = public_opportunity_url(signal.get("source_url"))
            if consulted_urls is not None and url not in consulted_urls:
                raise ValueError("source_not_consulted")
            name = field(signal, "project_name", 100)
            city = field(signal, "city", 40)
            stage = field(signal, "project_stage", 80)
            excerpt = field(signal, "evidence_text", 1200)
            from skills.bonim_public_map import _city, service_area_keys
            if _city(city) not in service_area_keys(areas):
                raise ValueError("outside_selected_areas")
            if re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:\+?972|0)[-\s]?\d(?:[-\s]?\d){7,9}", excerpt + " " + name):
                raise ValueError("contact_data_not_allowed")
            opportunity = signal.get("kind")
            if opportunity == "referral_partner":
                if not re.search(r"מפקח|פיקוח|ניהול פרויקט|אדריכל|עיצוב פנים|קבלן|contractor|architect|supervision|project management|interior design", excerpt, re.I):
                    raise ValueError("partner_scope_not_evidenced")
            elif opportunity == "private_home":
                if not re.search(r"בית פרטי|בתים פרטיים|בנייה פרטית|בית צמוד קרקע|וילה|private home|villa|detached house", excerpt, re.I):
                    raise ValueError("private_home_scope_not_evidenced")
            elif not re.search(r"מגורים|דירות|בית פרטי|residential|apartments|private home", excerpt, re.I):
                raise ValueError("residential_scope_not_evidenced")
            conventional = bool(re.search(r"חלונ|תריס|ויטרינ|דלת|window|shutter|door", excerpt, re.I))
            curtain = bool(re.search(r"קירות מסך|curtain wall", excerpt, re.I)
                           and not re.search(r"ללא קירות מסך|no curtain wall", excerpt, re.I))
            if opportunity in {"residential_project", "aluminum_rfq"} and curtain and (
                    not conventional or re.search(r"קירות מסך בלבד|curtain walls? only", excerpt, re.I)):
                rejected.append({"signal_index": index, "reason": "curtain_wall_scope_outside_focus",
                                 "source_url": url, "project_name": name})
                continue
            sizes = set(int(x) for x in re.findall(r"(?<!\d)(\d{1,4})\s*(?:דירות|apartments|units)", excerpt, re.I))
            units = next(iter(sizes)) if len(sizes) == 1 else None
            first_building_fit = opportunity in {"residential_project", "aluminum_rfq"} and conventional and units is not None and 12 <= units <= 30
            if key(city) not in key(excerpt) or key(stage) not in key(excerpt):
                raise ValueError("location_or_stage_not_evidenced")
            digest = hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            check = (source_checks or {}).get(digest, {})
            corroborated = (check.get("status") == "verified_current_page" and check.get("source_url") == url)
            observed = date(signal.get("observed_date"))
            if opportunity == "referral_partner" and signal.get("published_date") == "" and corroborated:
                published = None  # verified current professional activity, not a dated demand signal
            else:
                published = date(signal.get("published_date"))
            if (observed > today or (today - observed).days > 7
                    or (published is not None and (published > observed or (today - published).days > 90))):
                raise ValueError("stale_or_future_source")
            deadline = None
            from skills.public_demand import public_date_evidenced
            if signal.get("deadline") and opportunity != "aluminum_rfq":
                deadline = date(signal.get("deadline"))
                if deadline <= today or (published is not None and deadline < published) or not public_date_evidenced(excerpt, deadline):
                    raise ValueError("expired_or_unverified_deadline")
            if opportunity == "aluminum_rfq":
                deadline = date(signal.get("deadline"))
                if deadline <= today or deadline < published:
                    raise ValueError("expired_or_same_day_deadline")
                if not (re.search(r"אלומיניום|aluminium|aluminum", excerpt, re.I)
                        and re.search(r"מכרז|הצעות מחיר|הגשת הצעות|בקשת הצעה|tender|rfq", excerpt, re.I)
                        and public_date_evidenced(excerpt, deadline)):
                    raise ValueError("rfq_scope_or_deadline_not_evidenced")
                category = "rfq_needs_verification"
            elif opportunity == "residential_project":
                category = "research_prospect"
            elif opportunity == "private_home":
                category = "private_home_prospect"
            elif opportunity == "referral_partner":
                category = "referral_partner_prospect"
            else:
                raise ValueError("invalid_opportunity_kind")
            identity = (key(name), key(city))
            candidate_lot = lot(name)
            if candidate_lot and candidate_lot != lot(excerpt):
                raise ValueError("project_lot_not_evidenced")
            # A source-bound owner-registered opportunity is a continuation,
            # not a newly discovered lead. Permit revalidation of *only* its
            # exact canonical row; all other name/URL collisions remain blocked.
            from services.business_events.phase2_registration import registered_continuation_identity
            revenue_axis = ("private_homes" if opportunity=="private_home" else
                            "referral_partners" if opportunity=="referral_partner" else "residential_buildings")
            name_matches = known_names.get(identity, [])
            registered, continuation = None, None
            if len(name_matches)==1:
                continuation=registered_continuation_identity(name_matches[0],records=records,
                    project_name=name,city=city,source_url=url,revenue_axis=revenue_axis)
                registered=name_matches[0] if continuation else None
            other_urls = [(old_lot,old_city) for old_lot,old_city,row in known_urls.get(url, ())
                          if row is not registered]
            if (not identity[0] or not identity[1] or (name_matches and registered is None)
                    or (identity[0], "") in known_names
                    or url_conflict(other_urls, candidate_lot, identity[1])):
                raise ValueError("possible_existing_crm_record")
            if identity in seen or url_conflict(seen_urls.get(url, ()), candidate_lot, identity[1]):
                raise ValueError("batch_duplicate")
            # Reuse the current deterministic qualification skill, no learning
            # calls or false private contact/estimated-budget fields.
            lead = normalize({"name": name, "city": city, "project_stage": stage,
                              "work_type": "אלומיניום" if opportunity == "aluminum_rfq" else "",
                              "role": "יזם", "description": excerpt,
                              "source_type": "public_opportunity", "source_url": url})
            score = score_lead(enrich(lead), use_learning=False)
            if opportunity == "referral_partner":
                from skills.outreach_intelligence import draft_referral_interest
                draft = draft_referral_interest(name, city)
                next_action = "אמת תחום פעילות, אזור שירות, התאמה לשיתוף פעולה וערוץ פנייה עסקי."
            elif opportunity == "private_home":
                draft = draft_project_interest(name, city)
                next_action = "אמת שהצורך באלומיניום עדיין פתוח, את שלב הבנייה ואת ערוץ הפנייה המותר."
            else:
                draft = draft_project_interest(name, city)
                next_action = "אמת מקור, זהות פרויקט, זמינות עבודות אלומיניום וערוץ פנייה מורשה."
            contact = recommend_public_contact_route(signal, consulted_urls=consulted_urls)
            route_verified = bool(corroborated and check.get("contact_route_verified") is True
                                  and contact.get("source_url")
                                  and check.get("contact_page_url") == contact.get("source_url"))
            if route_verified:
                contact = {**contact, "status": "independently_verified_business_route",
                           "permission_verified": bool(check.get("public_invitation_evidence")),
                           "public_invitation_evidence": check.get("public_invitation_evidence"),
                           "decision_maker":check.get("public_decision_role"), "can_send": False}
            # Verification is scoped to public current evidence, not commercial
            # availability/consent. A verified dated RFQ gets a concrete
            # internal proposal task, never CRM creation or external submission.
            try:
                checked_at = datetime.datetime.fromisoformat(check.get("checked_at", ""))
                current_check = checked_at.tzinfo is not None and checked_at.astimezone(
                    ZoneInfo("Asia/Jerusalem")).date() == today
            except (ValueError, TypeError):
                current_check = False
            from skills.public_demand import public_demand_status
            demand = public_demand_status(excerpt, opportunity)
            if check.get("demand_status_conflict") or check.get("rfq_status_conflict") or check.get("demand_status") == "contradicted":
                demand = "contradicted"
            if demand == "contradicted":
                raise ValueError("source_demand_contradicted")
            open_rfq = bool(opportunity == "aluminum_rfq" and corroborated and route_verified
                            and current_check and not check.get("rfq_status_conflict") and not check.get("demand_status_conflict")
                            and conventional and demand == "active" and not re.search(r"מכרז.{0,20}(?:בוטל|נסגר)|tender.{0,20}(?:cancelled|closed)", excerpt, re.I))
            if open_rfq:
                next_action = "לבדוק תנאי סף, חבילת חלונות/תריסים, מפרט ותכולה, ולרכז טיוטת בקשת מסמכים לאישור לפני הדדליין."
            elif corroborated and opportunity == "aluminum_rfq":
                next_action = ("לאמת את ערוץ הרכש מול העמוד העסקי ואת זיהוי חבילת האלומיניום לפני הכנת טיוטה."
                               if not route_verified else "לברר התאמת תכולת האלומיניום לחלונות/תריסים ותנאי הסף; לא להגיש.")
            elif corroborated:
                next_action = (contact["next_action"] if not route_verified else
                               "לבדוק צורך פתוח והתאמה מסחרית לפי המקור המאומת; אין פנייה ללא אישור.")
            # Current public evidence can advance to internal commercial
            # qualification without pretending the person consented or the
            # project is profitable. A portfolio/dated building alone is NOT
            # a verified aluminum need. Partners evidence professional fit,
            # not willingness to collaborate.
            explicit_need = demand == "active"
            review_ready = bool(current_check and corroborated and explicit_need and (
                open_rfq or opportunity in {"private_home", "residential_project", "referral_partner"}))
            draft_ready = bool(review_ready and route_verified)
            internal_task = None
            if review_ready:
                # Preserve the original RFQ identity across stages and dates.
                task_id = hashlib.sha256(json.dumps(["public-rfq-review", *identity],
                                                   ensure_ascii=False).encode()).hexdigest()
                if opportunity == "referral_partner":
                    next_action = "בדוק התאמת פעילות לשיתוף פעולה, ערוץ עסקי ותנאי תגמול; הכן טיוטה לאישור בלבד."
                    gates = ["התאמת שיתוף פעולה ותנאי תגמול", "הרשאה וזהות נמען"]
                else:
                    next_action = ("בדוק תנאי סף, חבילת חלונות/תריסים, מפרט ותכולה, ולרכז טיוטת בקשת מסמכים לאישור לפני הדדליין."
                                   if open_rfq else
                                   "בדוק שהצורך עדיין פתוח, מפרט, עלות מלאה, התאמת ספק והתקנה; הכן בירור לאישור.")
                    gates = ["מפרט ותכולה מאומתים", "עלות ייצור והתקנה מספק מתאים", "רווחיות ותזרים", "הרשאה וזהות נמען"]
                internal_task = {"id": task_id, "subject": name, "owner": "מכירות",
                                 "source_url": url, "source_sha256": digest,
                                 "deadline": deadline.isoformat() if deadline else None,
                                 "internal_due": today.isoformat(), "next_action": next_action,
                                 "execution": "internal_review_only", "outreach_authorized": False,
                                 "commercial_status": "requires_source_based_assessment",
                                 "decision": "HOLD", "missing_gates": gates}
            qualified.append({
                "project_name": name, "city": city, "project_stage": stage,
                "category": category,
                "revenue_axis": revenue_axis,
                **(continuation or {}),
                "source_url": url, "source_sha256": digest, "published_date": published.isoformat() if published else None,
                "observed_date": observed.isoformat(), "deadline": deadline.isoformat() if deadline else None,
                "evidence_status": ("source_verified_candidate" if corroborated else
                                    "provider_consulted_unverified" if consulted_urls is not None else "supplied_unverified"),
                **({"source_checked_at": check["checked_at"]} if corroborated else {}),
                "score": score.score, "recorded_units": units, "first_building_fit": first_building_fit, "dedup_status": ("exact_registered_canonical_continuation" if registered else "no_exact_project_identity_match_review_required"),
                "next_action": next_action,
                "approval_draft": (f"טיוטת בירור פנימית בלבד — {name}, {city}. "
                                   f"נא לברר מסמכי חבילת האלומיניום, תנאי סף ומועד הגשה {deadline.isoformat()}; "
                                   "אין לשלוח ללא אישור ממוקד." if open_rfq else draft.body),
                "approval_required": True, "contact_route": contact,
                "demand_status": demand, "phase1_decision": "HOLD",
                "scope_evidence": excerpt if corroborated and current_check else None,
                "ready_for_approval": False,
                "phase1_missing_gates": ["verified_contact_permission", "commercial_fit_and_quality_review"],
                "verified_public_rfq": open_rfq, "draft_eligible": draft_ready, "internal_review_ready": review_ready,
                "internal_task": internal_task,
            })
            seen.add(identity)
            seen_urls.setdefault(url, []).append((candidate_lot, identity[1]))
        except (TypeError, ValueError) as exc:
            # Never return untrusted text, credentials or private contact data.
            reason = str(exc)
            if not re.fullmatch(r"[a-z_]{1,80}", reason):
                reason = "invalid_evidence"
            rejected.append({"signal_index": index, "reason": reason})

    # Project identity and contact-route identity are distinct. Keep the
    # two projects/sources, but never generate independent contact drafts for
    # a repeated business route before a unique recipient is verified.
    route_groups = {}
    for row in qualified:
        route = row["contact_route"]
        row["contact_identity_status"] = ("verified_unique_business_route" if row["draft_eligible"] else "unverified")
        if route.get("source_url"):
            route_groups.setdefault(route["source_url"], []).append(row)
    for group in route_groups.values():
        if len(group) < 2:
            continue
        aliases = [{"project_name": r["project_name"], "source_url": r["source_url"]} for r in group]
        for index, row in enumerate(group):
            row.update(contact_identity_status="shared_route_requires_reconciliation",
                       identity_review_primary=index == 0, contact_aliases=aliases,
                       approval_draft=None, draft_eligible=False, verified_public_rfq=False, internal_review_ready=False, internal_task=None,
                       next_action=("אמת ערוץ עסקי משותף וזהות היעד פעם אחת; שמור את שני המקורות."
                                    if index == 0 else "המתן לבירור הערוץ המשותף; אין משימה או טיוטה נוספת."))
    # Structured public map rows use the same canonical snapshot and result,
    # with a separate evidence category: no fabricated per-project webpage.
    if axis in {"all", "private_homes"}:
        from skills.bonim_public_map import review
        for batch in structured_sources:
            if batch.get("observed_date") == today.isoformat():
                qualified.extend(review(batch, records, today))
    axes = ("private_homes", "residential_buildings", "referral_partners")
    coverage = {name: {"candidate_count": sum(c["revenue_axis"] == name for c in qualified),
                       "status": "candidate_needs_verification" if any(c["revenue_axis"] == name for c in qualified)
                                 else "not_searched_in_this_batch" if axis != "all" and name != axis
                                 else "no_qualified_evidence_in_batch"}
                for name in axes}
    from urllib.parse import urlsplit
    sources = {}
    for row in qualified:
        host=urlsplit(row.get("source_url") or "").hostname
        if not host:
            continue
        source=sources.setdefault((row["revenue_axis"],host),{"screened":0,"verified_current":0,"internal_review_ready":0})
        source["screened"]+=1
        source["verified_current"]+=row.get("evidence_status")=="source_verified_candidate"
        source["internal_review_ready"]+=bool(row.get("internal_review_ready"))
    # Exact source-linked CRM records are measurements of recorded status,
    # not evidence of revenue, conversion cohort denominator or realized profit.
    recorded={}
    verified_linked={}
    for row in records:
        host=urlsplit(row.get("source_url") or "").hostname
        if host and row.get("external_source_key"):
            bucket=recorded.setdefault(host,{})
            status=str(row.get("status") or "unknown")
            bucket[status]=bucket.get(status,0)+1
            verification=str(row.get("source_verification_status") or "")
            if ("אסמכתת הודעה חתומה" in verification or "אסמכתת Gmail" in verification
                or verification in {"מקור אומת","אימות מקור הושלם","verified_current_page"}):
                item=verified_linked.setdefault(host,{"verified_rows":0,"recorded_proposals":0,"recorded_signed":0})
                item["verified_rows"]+=1
                item["recorded_proposals"]+=status=="הצעה נשלחה"
                item["recorded_signed"]+=status=="עסקה נחתמה"
    return {"status": "screened_read_only", "revenue_axis_coverage": coverage,
            "canonical_snapshot_sha256": context["snapshot_sha256"],
            "source_revision": spec["revision"], "crm_records_checked": len(records),
            "input_count": len(signals), "rejected": rejected,
            "source_performance": {"status": "not_verified",
                "reason": "source_specific_qualified_to_collected_profit_cohorts_not_verified",
                "allocation_basis": "evidence_fit_recency_and_documented_commercial_scenario_only",
                "actual_conversion": None, "actual_profit": None,
                "current_source_funnel":[{"axis":key[0],"source":key[1],**value} for key,value in sorted(sources.items())],
                "recorded_linked_crm_statuses":recorded,
                "verified_source_linked_stage_counts":verified_linked,
                "conversion_profit_blocker":"No verified same-cohort timestamps, contract/payment receipts and net costs per source; reconcile canonical records before ranking on realized returns"},
            "candidates": sorted(qualified, key=lambda a: (not a.get("draft_eligible"), a["category"] != "rfq_needs_verification", not a["first_building_fit"], -a["score"])),
            "verified_new_leads": 0, "verified_open_rfqs": sum(c["verified_public_rfq"] for c in qualified),
            "outreach_authorized": False, "crm_written": False, "sent_outreach": False}


def process_inbound(lead_data: dict[str, Any], session: Any = None) -> str:
    """
    Process an inbound lead (from form, Telegram, WhatsApp).
    Returns the saved lead_id.
    """
    from skills.lead_intelligence      import normalize, enrich, score_lead
    from skills.outreach_intelligence  import draft_inbound_response
    from skills.workflow_skills        import push_to_crm, update_lead_status
    from events.event_bus              import event_bus
    import events.event_types          as ET

    lead_data["is_inbound"] = True
    norm     = normalize(lead_data)
    enriched = enrich(norm)
    scored   = score_lead(enriched)

    inbound_text = lead_data.get("message") or lead_data.get("notes") or ""
    draft = draft_inbound_response(_scored_to_dict(scored), inbound_text)

    lead_dict = _scored_to_dict(scored)
    lead_dict["outreach_draft"]  = draft.body
    lead_dict["outreach_action"] = "inbound_response"
    lead_dict["is_inbound"]      = True
    lead_dict.update(_proposal_fields(lead_data))

    lead_id = ""
    try:
        lead_id = push_to_crm(lead_dict)
        event_bus.publish(
            ET.INBOUND_LEAD_RECEIVED,
            payload={"lead_id": lead_id, "score": scored.score,
                     "source": lead_data.get("source_type", "inbound")},
        )
    except Exception as e:
        log.error(f"[LeadAcquisition] inbound push failed: {e}", exc_info=True)

    return lead_id


def run_website_analysis(url: str, html: str = "") -> WebsiteAnalysisResult:
    """
    Run full website audit + SEO + content gaps + lead capture + priority plan.
    """
    from skills.website_growth import (
        site_audit, seo_intelligence, content_gap_detection,
        landing_page_suggestions, lead_capture_review, priority_planner,
    )
    from events.event_bus import event_bus
    import events.event_types as ET

    audit    = site_audit(url, html)
    seo      = seo_intelligence(audit)
    gaps     = content_gap_detection(audit)
    lc       = lead_capture_review(audit)
    tips     = landing_page_suggestions(audit)
    plan     = priority_planner(audit, gaps)

    event_bus.publish(
        ET.WEBSITE_ANALYSIS_REQUESTED,
        payload={"url": url, "audit_score": audit.raw_score, "lc_score": lc.score},
    )

    return WebsiteAnalysisResult(
        url=url,
        audit_score=audit.raw_score,
        lead_capture_score=lc.score,
        top_recommendations=tips,
        content_gaps=[{"topic": g.topic, "type": g.type, "priority": g.priority} for g in gaps[:8]],
        priority_plan=[{"title": p.title, "type": p.type, "impact": p.estimated_impact,
                        "effort": p.effort} for p in plan[:6]],
        evidence={"status": audit.evidence_status, "html_sha256": audit.html_sha256,
                  "title": audit.title or None, "description": audit.description or None,
                  "canonical_url": audit.canonical_url or None,
                  "live_fetch_verified": False, "indexing_verified": False,
                  "lead_delivery_verified": False, "sitewide_coverage_verified": False,
                  "content_gaps_are_suggestions_only": True},
        seo={
            "missing_city_pages": seo.missing_city_pages[:5],
            "keyword_gaps":       seo.keyword_gaps[:5],
            "local_seo_score":    seo.local_seo_score,
        },
    )


# ── Private helpers ────────────────────────────────────────────────────────────

def _session_id() -> str:
    import uuid
    return f"acq-{uuid.uuid4().hex[:8]}"


def _scored_to_dict(sl: Any) -> dict:
    lead = sl.lead
    return {
        "name":           lead.name,
        "phone":          lead.phone,
        "email":          lead.email,
        "city":           lead.city,
        "company":        lead.company,
        "role":           lead.role,
        "source_type":    lead.source_type,
        "source_url":     lead.source_url,
        "segment":        lead.segment,
        "is_inbound":     lead.is_inbound,
        "work_type":      getattr(lead, "work_type", ""),
        "project_stage":  getattr(lead, "project_stage", ""),
        "estimated_value": getattr(lead, "estimated_value", 0),
        "address":        getattr(lead, "address", ""),
        "decision_maker": getattr(lead, "decision_maker", ""),
        "score":          sl.score,
        "priority":       sl.priority,
        "fit_reasons":    sl.fit_reasons,
        "score_reason":   " | ".join(sl.fit_reasons),
        "next_action":    sl.next_action,
        "geo_fit_score":  sl.geo_fit_score,
        "notes":          " | ".join(sl.fit_reasons),
    }


def _proposal_fields(lead_data: dict[str, Any]) -> dict:
    try:
        from skills.proposal_readiness import evaluate
        readiness = evaluate(lead_data)
        return {
            **{k: lead_data.get(k) for k in (
                "work_type", "project_stage", "estimated_value", "source_file",
                "import_batch", "address", "decision_maker"
            ) if k in lead_data},
            "ready_for_proposal": str(readiness["ready_for_proposal"]).lower(),
            "missing_photos": str(readiness["missing_photos"]).lower(),
            "missing_plans": str(readiness["missing_plans"]).lower(),
            "missing_measurements": str(readiness["missing_measurements"]).lower(),
            "missing_address": str(readiness["missing_address"]).lower(),
            "missing_decision_maker": str(readiness["missing_decision_maker"]).lower(),
            "missing_budget": str(readiness["missing_budget"]).lower(),
            "missing_project_stage": str(readiness["missing_project_stage"]).lower(),
            "proposal_followup_date": readiness["proposal_followup_date"],
            "proposal_metadata": readiness["proposal_metadata"],
        }
    except Exception:
        return {}


def _work_item_to_dict(item: Any) -> dict:
    return {
        "lead_id":           item.lead_id,
        "lead_name":         item.lead_name,
        "action":            item.action,
        "channel":           item.channel,
        "draft":             item.draft,
        "priority":          item.priority,
        "approval_required": item.approval_required,
        "approval_status":   item.approval_status,
        "notes":             item.notes,
        "due_at":            item.due_at,
    }


def _plan_to_dict(plan: Any) -> dict:
    return {
        "goal":             plan.goal,
        "segments":         plan.segments,
        "source_types":     plan.source_types,
        "communities":      [
            {"name": c.name, "source_type": c.source_type,
             "url_hint": c.url_hint, "signal_type": c.signal_type}
            for c in plan.communities[:8]
        ],
        "search_intents":   [
            {"query": i.query, "source_type": i.source_type, "priority": i.priority}
            for i in plan.search_intents[:8]
        ],
        "outreach_strategy": plan.outreach_strategy,
        "notes":            plan.notes,
    }


def _save_discovery_session(session_id: str, goal: str, plan: Any, lead_count: int) -> None:
    try:
        from services.storage.models.lead_discovery import LeadDiscoveryModel
        from services.storage.db import get_session as _get_session
        ds = LeadDiscoveryModel(
            session_id=session_id,
            goal=goal,
            segments_json=str(plan.segments),
            source_types_json=str(plan.source_types),
            lead_count=lead_count,
            status="completed",
        )
        with _get_session() as s:
            s.add(ds)
    except Exception as e:
        log.warning(f"[LeadAcquisition] session save failed (non-critical): {e}")
