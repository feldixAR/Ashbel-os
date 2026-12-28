"""
api/routes/lead_ops.py — Lead Operations API
Phase 12–14: Lead Acquisition OS

Endpoints:
  POST /api/lead_ops/discover          — run acquisition from goal + signals
  POST /api/lead_ops/inbound           — process inbound lead
  POST /api/lead_ops/website           — run website growth analysis
  GET  /api/lead_ops/queue             — get current work queue
  GET  /api/lead_ops/discovery_plan    — get strategy from goal (no DB)
  POST /api/lead_ops/draft             — draft a message for a lead
  GET  /api/lead_ops/status            — summary counts
  GET  /api/lead_ops/brief/<id>        — AI briefing for a specific lead
  POST /api/lead_ops/batch_score       — batch score unscored leads
  POST /api/lead_ops/execute/<id>      — execute an approved outreach action
"""

import logging
from flask import Blueprint, request, jsonify
from api.middleware import require_api_key

log = logging.getLogger(__name__)
bp = Blueprint("lead_ops", __name__)


def _source_evidence_discovery(data, mode, *, client_factory=None):
    """Read-only review using live canonical CRM and explicit public evidence."""
    from engines.lead_acquisition_engine import review_public_opportunities, public_opportunity_areas
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    try:
        areas = public_opportunity_areas(data.get("areas"))
        context = {**load_business_context(), "governing_spec": load_governing_spec()}
        # Block before any model tool when the live source or policy is not verified.
        check = review_public_opportunities(context, [], areas)
        if check["status"] == "blocked":
            return jsonify({"success": False, **check}), 503
        if mode == "authorized_research":
            import datetime
            from zoneinfo import ZoneInfo
            from services.business_events.openai_responses import (
                research_public_opportunities, ProviderResponseError)
            from routing.provider_access import ProviderAccessBlocked
            try:
                today = datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
                from services.business_events.research_receipt import AXES
                axis = data.get("revenue_axis", "all")
                if not isinstance(axis, str) or axis not in AXES:
                    raise ValueError("invalid_revenue_axis")
                if client_factory is None:
                    from services.business_events.openai_responses import screen_live_opportunities
                    result = screen_live_opportunities(context, areas, axis=axis)
                    if result["status"] == "blocked":
                        return jsonify({"success": False, **result,
                                        "reason": "openai_research_access_not_authorized"
                                        if result.get("reason") == "openai_plan_access_pending" else result.get("reason")}), 503
                    return jsonify({"success": True, **result}), 200
                research = research_public_opportunities(areas, today, client_factory=client_factory, axis=axis)
                result = review_public_opportunities(
                    context, research["signals"], areas, today=today,
                    consulted_urls=research["consulted_urls"], axis=axis)
                result["research"] = {"search_calls": research["search_calls"],
                                      "consulted_sources": len(research["consulted_urls"]),
                                      "receipt_reused": research.get("reused", False),
                                      "previous_exact_repeats_skipped": research.get("previous_exact_repeats_skipped", 0),
                                      "revenue_axis": axis,
                                       "searched_at": research.get("searched_at"),
                                       "source_search_calls": research.get("source_search_calls", research["search_calls"]),
                                      "provider_trace": research["provider_trace"]}
            except ProviderAccessBlocked:
                return jsonify({"success": False, "status": "blocked",
                                "reason": "openai_research_access_not_authorized",
                                "sent_outreach": False, "crm_written": False}), 503
            except ProviderResponseError:
                return jsonify({"success": False, "status": "blocked",
                                "reason": "openai_source_receipt_unverified",
                                "sent_outreach": False, "crm_written": False}), 503
        else:
            result = review_public_opportunities(context, data.get("signals", []), areas)
        return jsonify({"success": result["status"] == "screened_read_only", **result}), 200
    except ValueError:
        return jsonify({"success": False, "reason": "invalid_research_input",
                        "sent_outreach": False, "crm_written": False}), 400
    except Exception as exc:
        log.warning("public research blocked: %s", type(exc).__name__)
        return jsonify({"success": False, "status": "blocked",
                        "reason": "research_source_unavailable",
                        "sent_outreach": False, "crm_written": False}), 503


@bp.route("/lead_ops/discover", methods=["POST"])
@require_api_key
def discover_leads():
    """Run lead acquisition pipeline from a business goal."""
    data    = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "invalid discovery request"}), 400
    mode = data.get("mode", "legacy")
    if mode in ("source_evidence", "authorized_research"):
        # No call-site provides a paid OpenAI transport while authorization
        # is pending. This route never enables legacy persistence.
        return _source_evidence_discovery(data, mode)
    if mode != "legacy":
        return jsonify({"success": False, "error": "unsupported discovery mode"}), 400
    goal    = data.get("goal") or ""
    signals = data.get("signals") or []

    if not goal:
        return jsonify({"success": False, "error": "goal required"}), 400

    try:
        from engines.lead_acquisition_engine import run_acquisition
        result = run_acquisition(goal=goal, signals=signals)
        return jsonify({
            "success":          True,
            "session_id":       result.session_id,
            "total_discovered": result.total_discovered,
            "new_leads":        result.new_leads,
            "duplicates":       result.duplicates,
            "work_queue":       result.work_queue,
            "discovery_plan":   result.discovery_plan,
            "errors":           result.errors,
        })
    except Exception as e:
        log.error(f"[lead_ops/discover] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/inbound", methods=["POST"])
@require_api_key
def process_inbound():
    """Process an inbound lead (from form/Telegram/WhatsApp)."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "invalid inbound request"}), 400
    if data.get("mode") in ("canonical_whatsapp", "canonical_whatsapp_reply", "canonical_gmail", "canonical_whatsapp_reply_draft"):
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        result = canonical_whatsapp_intake(data, reply=data.get("mode") in ("canonical_whatsapp_reply","canonical_whatsapp_reply_draft"),
                                           gmail=data.get("mode") == "canonical_gmail",
                                           draft=data.get("mode") == "canonical_whatsapp_reply_draft")
        success=result["status"] in ("verified","draft_ready")
        return jsonify({"success": success, **result}), 200 if success else 409
    if not data.get("name") and not data.get("phone"):
        return jsonify({"success": False, "error": "name or phone required"}), 400
    try:
        from engines.lead_acquisition_engine import process_inbound as _process
        lead_id = _process(lead_data=data)
        return jsonify({"success": True, "lead_id": lead_id})
    except Exception as e:
        log.error(f"[lead_ops/inbound] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/website", methods=["POST"])
@require_api_key
def website_analysis():
    """Run website growth analysis."""
    data = request.get_json(silent=True) or {}
    url  = data.get("url") or ""
    html = data.get("html") or ""
    if not url and not html:
        return jsonify({"success": False, "error": "url or html required"}), 400
    try:
        from engines.lead_acquisition_engine import run_website_analysis
        result = run_website_analysis(url=url, html=html)
        return jsonify({
            "success":             result.evidence["status"] == "page_markup_only",
            "error":               None if result.audit_score is not None else "לא התקבל HTML של דף מרונדר; אין ציון אתר מאומת.",
            "url":                 result.url,
            "audit_score":         result.audit_score,
            "lead_capture_score":  result.lead_capture_score,
            "top_recommendations": result.top_recommendations,
            "content_gaps":        result.content_gaps,
            "priority_plan":       result.priority_plan,
            "seo":                 result.seo,
            "evidence":            result.evidence,
        })
    except Exception as e:
        log.error(f"[lead_ops/website] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/queue", methods=["GET"])
@require_api_key
def lead_ops_queue():
    """Return current lead ops work queue."""
    limit = int(request.args.get("limit") or 50)
    try:
        from services.storage.repositories.lead_repo import LeadRepository
        repo  = LeadRepository()
        leads = repo.list_all(limit=limit)

        def _d(l):
            return {
                "id":             l.id,
                "name":           l.name,
                "status":         l.status,
                "score":          l.score,
                "source_type":    getattr(l, "source_type", None),
                "is_inbound":     str(getattr(l, "is_inbound", "false")).lower() in ("true", "1"),
                "outreach_action": getattr(l, "outreach_action", None),
                "outreach_draft":  getattr(l, "outreach_draft", None),
                "next_action":    l.next_action,
                "next_action_due": l.next_action_due,
                "meeting_suggested": str(getattr(l, "meeting_suggested", "false")).lower() in ("true", "1"),
                "city":           l.city,
                "phone":          l.phone,
                "segment":        getattr(l, "segment", None),
                "geo_fit_score":  getattr(l, "geo_fit_score", 0),
            }

        discovered    = [_d(l) for l in leads if getattr(l, "source_type", None) and
                         str(getattr(l, "is_inbound", "false")).lower() not in ("true", "1")]
        inbound       = [_d(l) for l in leads if str(getattr(l, "is_inbound", "false")).lower() in ("true", "1")]
        pending       = [_d(l) for l in leads if getattr(l, "outreach_draft", None)
                         and l.status not in ("סגור זכה", "לא רלוונטי")]
        needing_meeting = [_d(l) for l in leads if str(getattr(l, "meeting_suggested", "false")).lower() in ("true", "1")]

        return jsonify({
            "success":    True,
            "discovered": discovered,
            "inbound":    inbound,
            "pending_action": pending,
            "meeting_suggestions": needing_meeting,
            "counts": {
                "discovered": len(discovered),
                "inbound":    len(inbound),
                "pending_action": len(pending),
                "meeting_suggestions": len(needing_meeting),
            },
        })
    except Exception as e:
        log.error(f"[lead_ops/queue] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/discovery_plan", methods=["GET", "POST"])
@require_api_key
def discovery_plan():
    """Return discovery strategy for a goal — no DB required."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        goal = data.get("goal") or ""
    else:
        goal = request.args.get("goal") or ""

    if not goal:
        return jsonify({"success": False, "error": "goal required"}), 400

    try:
        from skills.source_discovery import discover_sources, explain_source_strategy
        plan = discover_sources(goal)
        return jsonify({
            "success":           True,
            "goal":              plan.goal,
            "segments":          plan.segments,
            "source_types":      plan.source_types,
            "communities":       [
                {"name": c.name, "source_type": c.source_type,
                 "url_hint": c.url_hint, "signal_type": c.signal_type}
                for c in plan.communities
            ],
            "search_intents":    [
                {"query": i.query, "source_type": i.source_type, "priority": i.priority}
                for i in plan.search_intents
            ],
            "outreach_strategy": plan.outreach_strategy,
            "explanation":       explain_source_strategy(plan),
            "notes":             plan.notes,
        })
    except Exception as e:
        log.error(f"[lead_ops/discovery_plan] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/draft", methods=["POST"])
@require_api_key
def draft_message():
    """Draft an outreach message for a lead."""
    data        = request.get_json(silent=True) or {}
    lead        = data.get("lead") or {}
    action_type = data.get("action_type") or "first_contact"
    extra       = data.get("extra") or {}

    try:
        if action_type in ("first_contact_preview", "first_contact_approval"):
            from services.integrations.verified_lead_intake import canonical_whatsapp_intake
            approve = action_type == "first_contact_approval"
            result = canonical_whatsapp_intake(data, first_contact=True, first_contact_approval=approve)
            success = result["status"] == ("first_contact_draft_approval_recorded" if approve
                                          else "first_contact_preview_only")
            return jsonify({"success": success, **result}), 200 if success else 409
        from skills.outreach_intelligence import (
            draft_first_contact, draft_followup,
            draft_meeting_request, draft_inbound_response, draft_comment_reply,
        )
        drafters = {
            "first_contact":   lambda: draft_first_contact(lead),
            "follow_up":       lambda: draft_followup(lead, extra),
            "meeting_request": lambda: draft_meeting_request(lead),
            "inbound_response": lambda: draft_inbound_response(lead, extra.get("inbound_text", "")),
            "comment_reply":   lambda: draft_comment_reply(extra, lead),
        }
        fn = drafters.get(action_type, drafters["first_contact"])
        draft = fn()
        return jsonify({
            "success":     True,
            "subject":     draft.subject,
            "body":        draft.body,
            "language":    draft.language,
            "channel":     draft.channel,
            "action_type": draft.action_type,
            "tone":        draft.tone,
            "requires_approval": draft.requires_approval,
            "notes":       draft.notes,
        })
    except Exception as e:
        log.error(f"[lead_ops/draft] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/status", methods=["GET"])
@require_api_key
def lead_ops_status():
    """Return lead ops summary counts for dashboard widget."""
    try:
        from services.storage.repositories.lead_repo import LeadRepository
        repo  = LeadRepository()
        leads = repo.list_all(limit=200)
        discovered  = sum(1 for l in leads if getattr(l, "source_type", None) and
                          str(getattr(l, "is_inbound", "false")).lower() not in ("true", "1"))
        inbound     = sum(1 for l in leads if str(getattr(l, "is_inbound", "false")).lower() in ("true", "1"))
        pending     = sum(1 for l in leads if getattr(l, "outreach_draft", None)
                          and l.status not in ("סגור זכה", "לא רלוונטי"))
        meetings    = sum(1 for l in leads if str(getattr(l, "meeting_suggested", "false")).lower() in ("true", "1"))
        return jsonify({
            "success":    True,
            "discovered": discovered,
            "inbound":    inbound,
            "pending_action": pending,
            "meeting_suggestions": meetings,
        })
    except Exception as e:
        log.error(f"[lead_ops/status] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# ── Phase 14: Brief / Batch Score / Execute ───────────────────────────────────

@bp.route("/lead_ops/brief/<lead_id>", methods=["GET"])
@require_api_key
def lead_brief(lead_id: str):
    """
    Return an AI-generated briefing for a specific lead.
    Uses Haiku for cheap, fast analysis — deterministic fallback always available.
    """
    try:
        from services.storage.repositories.lead_repo import LeadRepository
        from skills.outreach_intelligence import choose_action, choose_timing
        from skills.israeli_context import is_good_timing, get_best_send_window, geo_fit, get_hebrew_tone
        import datetime

        repo = LeadRepository()
        lead = repo.get(lead_id)
        if not lead:
            return jsonify({"success": False, "error": "lead not found"}), 404

        lead_dict = {
            "id":            lead.id,
            "name":          lead.name,
            "phone":         lead.phone,
            "email":         lead.email,
            "city":          lead.city,
            "company":       lead.company,
            "status":        lead.status,
            "score":         lead.score,
            "source_type":   getattr(lead, "source_type", ""),
            "segment":       getattr(lead, "segment", ""),
            "is_inbound":    str(getattr(lead, "is_inbound", "false")).lower() in ("true", "1"),
            "outreach_action": getattr(lead, "outreach_action", ""),
            "notes":         getattr(lead, "notes", ""),
        }

        # Deterministic signals (0 tokens)
        now         = datetime.datetime.now()
        good_time   = is_good_timing(now)
        send_window = get_best_send_window(now)
        city_fit    = geo_fit(lead.city or "")
        tone        = get_hebrew_tone(lead_dict.get("segment") or "")
        action      = choose_action(lead_dict)
        timing      = choose_timing(lead_dict)

        # AI briefing summary (Haiku — cheap)
        ai_summary = _build_lead_briefing(lead_dict, action, tone)

        return jsonify({
            "success":      True,
            "lead_id":      lead.id,
            "name":         lead.name,
            "score":        lead.score,
            "status":       lead.status,
            "city":         lead.city,
            "geo_fit":      city_fit,
            "recommended_action": action.action,
            "recommended_channel": action.channel,
            "tone":         tone,
            "good_time_now": good_time,
            "best_send_window": send_window,
            "timing_notes": timing.reason,
            "ai_summary":   ai_summary,
        })
    except Exception as e:
        log.error(f"[lead_ops/brief] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


def _build_lead_briefing(lead: dict, action, tone: str) -> str:
    """Generate AI briefing using Haiku. Falls back to deterministic summary."""
    try:
        from routing.model_router import model_router
        from routing.cost_tracker import cost_tracker

        system = (
            "אתה עוזר מכירות של אשבל אלומיניום. "
            "צור תקציר מכירתי קצר בעברית לנציג המכירות לפני שיחה עם ליד. "
            "עד 3 משפטים. כלול: מה לדגיש, מה לשאול, ואיך לגשת."
        )
        user = (
            f"ליד: {lead.get('name')} | עיר: {lead.get('city')} | "
            f"ציון: {lead.get('score')} | סטטוס: {lead.get('status')} | "
            f"פעולה מומלצת: {action.action} | ערוץ: {action.channel} | "
            f"הערות: {lead.get('notes') or ''}"
        )
        result = model_router.call(
            task_type="classification",
            system_prompt=system,
            user_prompt=user,
            priority="cheap",
            max_tokens=150,
        )
        cost_tracker.flush_to_session_log("lead_brief_endpoint")
        return result
    except Exception:
        # Deterministic fallback
        return (
            f"ליד {lead.get('name')} מ{lead.get('city') or 'לא ידוע'}, "
            f"ציון {lead.get('score') or 0}. "
            f"פעולה מומלצת: {action.action} ({action.channel}). "
            f"טון מומלץ: {tone}."
        )


@bp.route("/lead_ops/batch_score", methods=["POST"])
@require_api_key
def batch_score_leads():
    """
    Batch-score unscored or low-scored leads using call_batch().
    Body: { "rescore_all": false, "limit": 20 }
    """
    data       = request.get_json(silent=True) or {}
    rescore_all = bool(data.get("rescore_all", False))
    limit       = min(int(data.get("limit") or 20), 50)

    try:
        from services.storage.repositories.lead_repo import LeadRepository
        from engines.lead_engine import compute_score
        from routing.model_router import model_router
        from routing.cost_tracker import cost_tracker

        repo  = LeadRepository()
        leads = repo.list_all(limit=limit)

        # Filter to unscored (or all if rescore_all)
        targets = [l for l in leads if rescore_all or not l.score or l.score == 0]
        if not targets:
            return jsonify({"success": True, "scored": 0, "message": "אין לידים לדירוג"})

        # Deterministic scoring via lead_engine (0 tokens) for all
        scored_results = []
        for lead in targets:
            score = compute_score(lead)
            repo.update_score(lead.id, score)
            scored_results.append({"lead_id": lead.id, "name": lead.name, "score": score})

        # AI enrichment: batch-generate score explanations for top 5 (Haiku)
        top5 = sorted(scored_results, key=lambda x: x["score"], reverse=True)[:5]
        if top5:
            prompts = [
                f"ליד {r['name']}, ציון {r['score']}/100. הסבר קצר (עד 10 מילים) מדוע הציון הזה."
                for r in top5
            ]
            system = "אתה מנהל מכירות. הסבר ציוני לידים בעברית קצרה."
            try:
                explanations = model_router.call_batch(
                    task_type="classification",
                    system_prompt=system,
                    user_prompts=prompts,
                    priority="cheap",
                    max_tokens=50,
                )
                cost_tracker.flush_to_session_log("batch_score_endpoint")
                for r, ex in zip(top5, explanations):
                    r["explanation"] = ex
            except Exception:
                pass   # explanations are optional

        return jsonify({
            "success": True,
            "scored":  len(scored_results),
            "top_5":   top5,
            "message": f"דורגו {len(scored_results)} לידים",
        })
    except Exception as e:
        log.error(f"[lead_ops/batch_score] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/execute/<approval_id>", methods=["POST"])
@require_api_key
def execute_outreach(approval_id: str):
    """
    Resolve an outreach draft approval without sending a message.
    Delegates to ApprovalRepository.resolve() for DB update, then emits
    APPROVAL_GRANTED/DENIED, logs activity, publishes LEAD_OUTREACH_APPROVED,
    and records learning outcome.
    Body: { "action": "approve" | "deny", "note": "..." }
    """
    data   = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "invalid approval request"}), 400
    action = data.get("action") or "approve"
    note   = data.get("note") or ""

    if action == "send":
        # Approval itself remains draft-only; a separate authenticated,
        # explicitly confirmed request must bind the exact reviewed draft.
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        result = canonical_whatsapp_intake({**data, "reviewed": True, "approval_id": approval_id},
                                           reply=True, send=True)
        success = result["status"] == "accepted"
        return jsonify({"success": success, **result}), 200 if success else 409

    if action not in ("approve", "deny"):
        return jsonify({"success": False, "error": "action must be approve or deny"}), 400

    try:
        from services.storage.repositories.approval_repo import ApprovalRepository
        from events.event_bus import event_bus
        import events.event_types as ET
        import json as _json

        repo   = ApprovalRepository()
        status = "approved" if action == "approve" else "denied"
        result = repo.resolve(approval_id, status=status,
                               resolved_by="lead_ops_api", note=note)

        if not result:
            return jsonify({"success": False,
                            "error": "approval not found or already resolved"}), 404

        if result.action == "canonical_whatsapp_reply_draft":
            return jsonify({"success":True,"approval_id":approval_id,"status":status,
                            "sent_outreach":False,"mode":"draft_only"})
        # Emit APPROVAL_GRANTED/DENIED (canonical event for audit trail)
        event_type = ET.APPROVAL_GRANTED if action == "approve" else ET.APPROVAL_DENIED
        event_bus.publish(event_type, payload={
            "approval_id": approval_id,
            "action":      result.action,
            "resolved_by": "lead_ops_api",
            "task_id":     result.task_id,
        })

        details = result.details or {}
        if isinstance(details, str):
            try:    details = _json.loads(details)
            except Exception: details = {}
        lead_id   = details.get("lead_id") or ""
        lead_name = details.get("lead_name") or ""
        channel   = details.get("channel") or ""
        body      = details.get("body") or details.get("draft_body") or ""

        if action == "approve" and lead_id:
            from services.storage.db import get_session
            from services.storage.models.activity import ActivityModel
            with get_session() as s:
                s.add(ActivityModel(
                    lead_id=lead_id,
                    activity_type="note",
                    subject=f"הודעת פנייה אושרה — {channel}",
                    notes=body[:500],
                    outcome="completed",
                    performed_by="lead_ops_api",
                ))
            event_bus.publish(
                ET.LEAD_OUTREACH_APPROVED,
                payload={"lead_id": lead_id, "lead_name": lead_name,
                         "channel": channel, "approval_id": approval_id},
            )
            try:
                from skills.learning_skills import record_template_outcome
                if body:
                    record_template_outcome(
                        template_type="outreach",
                        template_text=body[:500],
                        outcome="approved",
                        segment=details.get("action_type"),
                        channel=channel,
                    )
            except Exception:
                pass

        return jsonify({
            "success":     True,
            "approval_id": approval_id,
            "status":      status,
            "sent_outreach": False,
            "lead_id":     lead_id,
            "lead_name":   lead_name,
        })
    except Exception as e:
        log.error(f"[lead_ops/execute] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route("/lead_ops/draft_refine", methods=["POST"])
@require_api_key
def refine_draft():
    """Refine an existing draft body with a natural language instruction (Haiku-speed)."""
    data        = request.get_json(silent=True) or {}
    body        = (data.get("body") or "").strip()
    instruction = (data.get("instruction") or "").strip()
    lead        = data.get("lead") or {}

    if not body or not instruction:
        return jsonify({"success": False, "error": "body and instruction required"}), 400

    try:
        from routing.model_router import model_router
        from config.business_registry import get_active_business
        profile = get_active_business()

        system = (
            f"אתה עוזר לעריכת טיוטות פניות עסקיות עבור {profile.name} — {profile.domain}. "
            "ענה בעברית בלבד. החזר רק את הטיוטה המעודכנת, ללא כותרות, ללא הסברים."
        )
        user = (
            f"ערוך את הפנייה לפי ההנחיה הבאה.\n\n"
            f"הנחיה: {instruction}\n\n"
            f"שם הלקוח: {lead.get('name', 'לקוח')}\n\n"
            f"פנייה מקורית:\n{body}"
        )

        refined = model_router.call(
            task_type="draft_refine",
            system_prompt=system,
            user_prompt=user,
            priority="balanced",
            max_tokens=500,
        )
        from routing.fallback_policy import FALLBACK_RESPONSE
        if refined.strip().startswith("[שגיאה") or refined.strip() == FALLBACK_RESPONSE.strip():
            return jsonify({"success": False, "error": "המודל אינו זמין כרגע — נסה שוב"}), 503
        return jsonify({"success": True, "body": refined.strip()})
    except Exception as e:
        log.error(f"[draft_refine] {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500

