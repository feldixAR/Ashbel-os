"""Read-only projections of the existing verified business snapshot."""
import re


def _public_text(value, limit=700):
    return re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+|0\d[-\d ]{7,12}", "…", str(value))[:limit]


def marketing_plan(context):
    """Project the existing approved work item; never invent a second plan."""
    candidates = [a for a in context.get("actions", [])
                  if a.get("subject") == "תקשורת שיווקית ואימייל עסקי"]
    if len(candidates) != 1:
        return {"status": "unverified", "reason": "missing_or_ambiguous_plan"}
    item = candidates[0]
    evidence = item.get("evidence") or {}
    if (not context.get("snapshot_sha256")
            or evidence.get("snapshot_sha256") != context["snapshot_sha256"]
            or not re.fullmatch(r"'תור עבודה'!A(\d+):H\1", evidence.get("range", ""))
            or not all(isinstance(item.get(k), str) and item[k].strip()
                       for k in ("action", "status", "due", "owner", "disposition"))):
        return {"status": "unverified", "reason": "missing_or_mismatched_evidence"}
    return {"status": "source_recorded_only", "ref": evidence["range"],
            "snapshot_sha256": context["snapshot_sha256"],
            "next_action": _public_text(item["action"]), "recorded_status": _public_text(item["status"]),
            "due": _public_text(item["due"]), "owner": _public_text(item["owner"]),
            "disposition": item["disposition"],
            "outreach_authorized": False, "spend_authorized": False}


def owner_tasks(context, *, outstanding=(), stage2=()):
    """Separate internal task dates from real calendar appointments."""
    from datetime import date
    groups={"today":[],"overdue":[],"pending":[],"new":[]}
    try:
        day=date.fromisoformat(context.get("as_of_date_il"))
    except (TypeError,ValueError):
        return groups
    seen=set()
    # Use Stage 2 evidence as the latest follow-up on the same canonical lead
    # or opportunity, not a second row beside its older source-screening task.
    stage2_leads={lead for item in stage2 for lead in [item.get("lead_id"),*(item.get("linked_lead_ids") or [])] if lead}
    stage2_opportunities={ident for item in stage2 for ident in [item.get("opportunity_id"),*(item.get("linked_opportunity_ids") or [])] if ident}
    stage2_lead_rows={}
    for record in context.get("prospect_records",[]):
        match=re.fullmatch(r"'לידים'!A(\d+):[A-Z]+\1", record.get("range") or "")
        if match and record.get("id"):
            stage2_lead_rows[match.group(1)]=record["id"]
    from services.integrations.business_source import _LEAD_REF, _contact_action
    for row in [*(context.get("actions") or []),*(context.get("lead_followups") or [])]:
        evidence=row.get("evidence") or {}
        if row.get("lead_id") in stage2_leads and not row.get("contact_identity_review"):
            continue
        linked_ids={stage2_lead_rows.get(m.group(1)) for m in _LEAD_REF.finditer(evidence.get("source_reference") or "")}
        if (len(linked_ids)==1 and linked_ids.issubset(stage2_leads) and row.get("kind")=="customer"
                and not row.get("contact_identity_review") and _contact_action(row.get("recorded_action",row.get("action")))):
            continue
        if evidence.get("snapshot_sha256") != context.get("snapshot_sha256"):
            continue
        ref=evidence.get("range")
        if not isinstance(ref,str) or not ref or ref in seen or row.get("disposition")=="completed":
            continue
        seen.add(ref)
        due=row.get("due_date")
        try:
            deadline=date.fromisoformat(due)
        except (ValueError,TypeError):
            deadline=None
        group="overdue" if deadline and deadline<day else "today" if deadline==day else "pending"
        if not deadline and row.get("status") in ("חדש","new"):
            group="new"
        groups[group].append({"ref":ref,"subject":_public_text(row.get("subject") or "לא אומת",100),
            "next_action":_public_text(row.get("action") or "לא אומת",200),
            "status":_public_text(row.get("status") or "לא אומת",100),
            "owner":_public_text(row.get("owner") or "לא אומת",80),
            "due_date":deadline.isoformat() if deadline else None})
    for item in [*stage2,*(item for item in outstanding if item.get("opportunity_id") not in stage2_opportunities
                           and item.get("lead_id") not in stage2_leads)]:
        ref=item.get("ref")
        if not ref or ref in seen:
            continue
        seen.add(ref)
        try:
            deadline=date.fromisoformat(item.get("due_date"))
        except (TypeError,ValueError):
            deadline=None
        group="overdue" if deadline and deadline<day else "today" if deadline==day else "pending"
        groups[group].append({**item,"subject":_public_text(item.get("subject") or "לא אומת",100)} if ref.startswith("stage2:") else item)
    return groups


def outstanding_public_tasks(day):
    """Read prior audited candidate tasks from existing event history; no shadow queue.
    Prior-day missing input remains a stale internal verification task, not a new lead.
    """
    from datetime import date
    from services.business_events.runtime import _public_task_history
    from services.storage.db import get_session
    if not day:
        return []
    date.fromisoformat(day)
    found={}
    with get_session() as session:
        for event_day, _, event in _public_task_history(session, day):
            output=event.output or {}
            research=output.get("public_opportunity_research") or {}
            candidates={r.get("internal_task",{}).get("id"):r for r in research.get("candidates",[]) if r.get("internal_task")}
            for task in (output.get("ceo_decision") or {}).get("public_opportunity_tasks",[]):
                candidate=candidates.get(task.get("id"))
                if not candidate:
                    continue
                ident=candidate.get("opportunity_id") or opportunity_identity(candidate)
                try:
                    due=date.fromisoformat(task["internal_due"]).isoformat()
                except (ValueError,TypeError,KeyError):
                    continue
                old=found.get(ident)
                if old:
                    old["due_date"]=min(old["due_date"],due)
                    continue
                stale=event_day!=day
                found[ident]={"ref":task["id"],"opportunity_id":ident,"subject":_public_text(task.get("subject"),100),
                  "next_action":("אמת מחדש את הצורך והראיות לפני קידום; " if stale else "")+_public_text(task.get("next_action"),200),
                  "status":"HOLD — ראיה מיום קודם" if stale else candidate.get("phase1_decision","HOLD"),
                  "owner":_public_text(task.get("owner"),80),"due_date":due,"event_id":event.id}
    return [task for ident,task in found.items() if opportunity_decision(ident)!="REJECT"]


def project_candidate(row, *, event_id=None, council=None):
    """One owner-visible decision projection shared by chat and scheduled overview."""
    fields=("opportunity_id","project_name","city","revenue_axis","source_url","phase1_decision","next_action",
            "evidence_status","ready_for_approval","phase1_qa_task_id","project_stage","published_date",
            "source_checked_at","scope_evidence","phase1_missing_gates","likelihood","likelihood_reason",
            "observed_date","deadline","demand_status","contact_identity_status","phase1_qa_reason",
            "registered_crm_lead_id","new_discovery")
    projected={k:row.get(k) for k in fields}
    route=row.get("contact_route") or {}
    projected["contact_route"]={k:route.get(k) for k in ("status","source_url","permission_verified","public_invitation_evidence","decision_maker")}
    task=row.get("internal_task") or {}
    projected["internal_task"]={k:task.get(k) for k in ("owner","internal_due","deadline","next_action")}
    projected["likelihood"]=projected.get("likelihood") or "לא אומתה הסתברות סגירה"
    projected["likelihood_reason"]=projected.get("likelihood_reason") or (
        "ראיה נוכחית ונבדקה טיוטה; סיכויי סגירה טרם נמדדו" if row.get("ready_for_approval")
        else "חסרות ראיות לקידום; סיכויי סגירה טרם נמדדו")
    ident=projected.get("opportunity_id")
    current=opportunity_decision_record(ident) if isinstance(ident,str) and re.fullmatch(r"[0-9a-f]{64}",ident) else None
    if current:
        projected.update(owner_decision=current["decision"], rejection_reason=current.get("reason"),
                         decision_at=current.get("decided_at"),decision_event_id=current.get("event_id"))
    if current and current.get("decision")=="REJECT":
        projected.update(phase1_decision="REJECT",ready_for_approval=False,
                         next_action="נדחתה על ידי הבעלים; פתיחה מחדש מחייבת החלטה מפורשת")
    elif current and current.get("decision")=="REOPENED" and row.get("owner_decision")!="REOPENED":
        projected.update(phase1_decision="HOLD",ready_for_approval=False,
                         next_action="נפתחה מחדש; נדרש אימות עדכני מחדש")
    if projected.get("ready_for_approval"):
        projected["approval_draft"]=row.get("approval_draft")
    projected["event_id"]=event_id
    commercial=row.get("commercial_evidence") or {}
    projected["commercial_evidence"]={k:commercial.get(k) for k in (
        "kind","scope_of_decision","open_questions","deferred_before_commitment","tender_eligibility_verified",
        "scenario_margin_ils_ex_vat","estimated_profit_ils","verified_actual_profit","binding_quote")}
    projected["commercial_evidence"]["supplier_references"]=[
        {k:r.get(k) for k in ("ref","source_reference","scope_and_terms")} for r in commercial.get("supplier_evidence",[])[:2]]
    if council and council.get("status") in {"native_phase1_review_audited","native_hold_review_audited"}:
        finding=next((x for x in council.get("decisions",[]) if x.get("opportunity_id")==ident),{})
        projected["council_decision"]={k:finding.get(k) for k in ("decision","alternatives","chosen_action","reason","department_questions")}
        projected["council_findings"]=[]
        for phase in ("round_one","round_two"):
            for role,packet in (council.get(phase) or {}).items():
                record=next((x for x in packet.get("phase1_findings",[]) if x.get("opportunity_id")==ident),None)
                if record:
                    projected["council_findings"].append({"role":role,"round":phase,"assessment":record.get("assessment"),
                        "open_questions":record.get("open_questions"),"peer_questions":record.get("peer_questions")})
    # Read the existing attestation, never infer model execution from its label.
    if row.get("phase1_qa_mode")=="subscription_agent_attested" and projected.get("phase1_qa_task_id"):
        try:
            from services.storage.db import get_session
            from services.storage.models.task import TaskModel
            from services.business_events.subscription_review import verified_subscription_task
            with get_session() as session:
                proof=session.get(TaskModel,projected["phase1_qa_task_id"])
                valid=verified_subscription_task(proof,ident,row.get("phase1_qa_material_sha256"),row.get("phase1_qa_packet_sha256"),row.get("phase1_qa_source_event_id"),row.get("phase1_qa_outcome")=="approved")
                if not valid:
                    raise ValueError("subscription_receipt_unverified")
                out=proof.output_data
                artifacts=[]
                for a in out["receipt"]["artifacts"]:
                    if ident not in a["candidate_ids"]: continue
                    artifacts.append({"phase":a["phase"],"role":a["role"],"task_ref":a["task_ref"],"sha256":a["sha256"],"text":a["text"],
                        "peer_finding":a["peer_findings"].get(ident),"determination":a["candidate_determinations"].get(ident)})
                projected["subscription_review"]={"status":"subscription_agent_attested","task_id":proof.id,"receipt_sha256":out["receipt_sha256"],
                    "platform_execution_independently_verified":False,"artifacts":artifacts}
        except (ValueError,KeyError,TypeError):
            projected["subscription_review"]={"status":"subscription_receipt_unverified","artifacts":[]}
            projected.update(ready_for_approval=False,phase1_decision="HOLD")
            projected.pop("approval_draft",None)
    elif row.get("phase1_decision")=="QUALIFIED":
        projected["subscription_review"]={"status":"awaiting_subscription_review","artifacts":[]}
    return projected


def overview(context, spec, *, outstanding=()):
    source = context.get("dashboard_metrics") or {}
    review = context.get("lead_review") or {}
    if (context.get("health") != "read_ok" or not context.get("snapshot_sha256")
            or context.get("source_freshness") != "verified_same_version"
            or spec.get("health") != "read_ok" or not spec.get("revision")
            or "10ג. עומק מקצועי ותצוגת מחלקות" not in spec.get("text", "")
            or source.get("status") != "source_recorded_only"):
        raise ValueError("unverified")
    counts = {key: review.get(key) for key in (
        "active_unclosed_records", "dated_due_today", "dated_overdue",
        "missing_next_action", "missing_followup_date")}
    if any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("missing counts")
    pipeline = context.get("pipeline_counts") or {}
    if (set(pipeline) != {"חדש", "מעקב", "אין מענה", "בטיפול", "הצעה נשלחה", "אחר"}
            or any(type(v) is not int or v < 0 for v in pipeline.values())
            or sum(pipeline.values()) != counts["active_unclosed_records"]):
        pipeline = {}
    paused = context.get("marketing_paused") is not False
    ready = context.get("capacity_state") == "confirmed"
    allowed = not paused and ready and context.get("lead_acquisition_allowed") is True
    due = counts["dated_due_today"] + counts["dated_overdue"]
    action = (f"לבדוק תחילה {due} רשומות שמועדן היום או עבר ולהצליב עם הבטחות ללקוח."
              if due else "לבדוק הצעות פתוחות מול תכולת הספק ועלות ההתקנה לפני הרחבת הצבר.")
    plan = marketing_plan(context)
    if paused:
        reason = "שיווק יזום מושהה. אין לפרסם או לרכוש לידים."
    elif not allowed:
        reason = "אין אישור להרחבת הצבר. לבדוק תחילה קיבולת ייצור והתקנה."
    else:
        reason = "להעדיף ניסוי אורגני קטן לפני קניית מודעות. נדרש אישור לפני פרסום."
    metrics = {}
    for key in ("actual_profit", "monthly_profit_target", "contracts", "collected",
                "cashflow", "revenue", "expected_collection", "target_gap"):
        row = source["metrics"][key]
        metrics[key] = {k: re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+|0\d[-\d ]{7,12}", "…", str(row[k]))[:220]
                        for k in ("label", "value", "ref")}
    reason += (f" יעד רווח חודשי לפי לוח הבקרה: {metrics['monthly_profit_target']['value']}; "
               f"רווח בפועל: {metrics['actual_profit']['value']}; "
               f"פער ליעד: {metrics['target_gap']['value']}. תיעוד מקור בלבד, לא אימות חשבונאי.")
    if pipeline:
        reason += (f" לפי סטטוס הלידים יש {pipeline['חדש']} חדשות, "
                   f"{pipeline['מעקב']} במעקב ו־{pipeline['הצעה נשלחה']} במצב הצעה נשלחה. "
                   "רשומה חדשה אינה עסקה.")
    if plan["status"] == "source_recorded_only":
        reason += (f"\nתוכנית השיווק הקיימת ({plan['ref']}): {plan['recorded_status']}. "
                   f"פעולה רשומה: {plan['next_action']}. אחראי: {plan['owner']}. "
                   f"מועד פנימי: {plan['due']}.")
        if plan["disposition"] == "completed":
            experiment = "הרשומה מסומנת סגורה; לבדוק ראיית קבלה לפני פתיחת שלב נוסף."
        else:
            experiment = "להמשיך מהפעולה הרשומה בתוכנית, בלי להכין מחדש תוצרים שדווחו כקיימים."
        draft = "אין טיוטה חדשה: תחילה לבדוק את התוצרים והראיות הקיימים."
    else:
        reason += " תוכנית השיווק הקיימת לא אומתה באופן חד-משמעי."
        experiment = "לא להקים תוכנית חלופית. לאמת את הרשומה הקיימת בתור העבודה."
        draft = "לא הוכנה טיוטה ללא מקור מאומת."
    if not allowed:
        experiment += " אין להפעיל קמפיין, לפרסם או לבצע פנייה."
    else:
        experiment += " כל פרסום, פנייה או הוצאה מחייבים אישור ממוקד."
    from services.business_events.stage2_owner_tasks import stage2_owner_task_projection
    stage2=stage2_owner_task_projection(context)
    return dict(marketing_plan=plan, pipeline=pipeline, reported_date=source.get("reported_date"), channels=source.get("channels", {}),
                counts=counts, metrics=metrics, action=action, marketing=reason + " " + action,
                capacity="קיבולת מאומתת" if ready else "קיבולת לא מאושרת",
                experiment=experiment,
                measure="לתעד מקור, פניות עם תוכנית, הצעות, סגירות ורווח אחרי עלות שיווק וזמן עבודה. אם אין פנייה מתאימה בשבוע, לעצור ולשנות מסר. אין נתוני המרה מאומתים להשוואת ערוצים.",
                draft=draft,
                date=context.get("as_of_date_il"), revision=spec["revision"],
                stage2_followup_projection={k:v for k,v in stage2.items() if k!="items"},
                tasks=owner_tasks(context,outstanding=outstanding,stage2=stage2["items"]))


def goal_progress(context, spec, priorities):
    """One read-only projection in the existing management event, not a new queue.

    A fresh read verifies what the dashboard records, not accounting truth.
    Activity quotas are intentionally withheld until economics/capacity are proven.
    """
    from datetime import date, timedelta

    fingerprint = context.get("snapshot_sha256")
    dashboard = context.get("dashboard_metrics") or {}
    policy = spec.get("text", "")
    if (context.get("health") != "read_ok" or not fingerprint
            or context.get("source_freshness") != "verified_same_version"
            or not context.get("source_version")
            or spec.get("health") != "read_ok" or not spec.get("revision")
            or not all(token in policy for token in (
                "שגרת עבודה להשגת היעד העסקי", "31.12.2026", "15.2.2027",
                "10.5.2027", "100,000"))
            or dashboard.get("status") != "source_recorded_only"
            or dashboard.get("snapshot_sha256") != fingerprint):
        return {"status": "blocked", "reason": "goal_source_or_policy_unverified",
                "external_execution": False, "source_write": False}
    try:
        today = date.fromisoformat(context["as_of_date_il"])
    except (ValueError, KeyError, TypeError):
        return {"status": "blocked", "reason": "goal_review_date_unverified",
                "external_execution": False, "source_write": False}
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    thursday = sunday + timedelta(days=4)
    deadline = min(thursday, date(2026, 12, 31)) if today <= date(2026, 12, 31) else thursday
    # After Thursday, use the next workday for newly proposed internal work.
    if deadline < today:
        deadline = sunday + timedelta(days=7)
    def recorded_due(value):
        # Explicit date literals are not phone numbers. Preserve their original
        # spelling while applying the normal redaction to free-text deadlines.
        value = value or "לא תועד"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}([./]\d{4})?", value):
            return value
        return _public_text(value, 160)

    items, seen = [], set()
    for item in priorities[:3]:
        evidence = item.get("evidence") or {}
        ref = evidence.get("range", "")
        if (ref in seen or evidence.get("snapshot_sha256") != fingerprint
                or not re.fullmatch(r"'(?:תור עבודה|לידים)'!A(\d+):[A-Z]+\1", ref)
                or item.get("disposition") != "actionable" or item.get("blocked_reasons")):
            continue
        seen.add(ref)
        items.append({
            "ref": ref, "owner": _public_text(item.get("owner") or "לשכה — לאמת אחראי", 160),
            "internal_due": (today if today <= thursday else sunday + timedelta(days=7)).isoformat(),
            "recorded_due": (recorded_due(item.get("due")) if item.get("contact_identity_review")
                             else _public_text(item.get("due") or "לא תועד", 160)),
            "recorded_status": _public_text(item.get("status") or "לא תועד", 160),
            "deliverable": "ראיה אחת לצעד הרשום או חסם מנומק באותה רשומה",
            "next_action": _public_text(item.get("action") or "לאמת צעד קיים"),
            "execution": "not_verified", "outreach_authorized": False,
            **({"contact_identity_review": True,
                "related_records": [{**{k: _public_text(row.get(k, ""), 160)
                                       for k in ("id", "range", "recorded_status")},
                                     "recorded_due": recorded_due(row.get("recorded_due"))}
                                    for row in item["contact_alias_records"]],
                "related_tasks": [{"ref": _public_text(task["evidence"]["range"], 160),
                                   "recorded_due": recorded_due(task.get("due")),
                                   "recorded_status": _public_text(task.get("status") or "לא תועד", 160)}
                                  for task in item["contact_source_tasks"]]}
               if item.get("contact_identity_review") else {}),
        })
    fields = {
        "records": ("CRM", "לאמת סטטוס ותקופת מדידה של רשומות"),
        "delivered_historical": ("מכירות", "להצליב הצעות שנמסרו בתקופה עם אסמכתאות"),
        "historical_proposals_value": ("מכירות", "לאמת צבר פעיל ושווי הצעות שקולות"),
        "contracts": ("מכירות", "לבדוק חתימות ותאריך מול הצעות באותה תקופה"),
        "revenue": ("כספים", "להצליב אסמכתאות הכנסה לפי מודל העסק"),
        "gross_profit": ("כספים", "לאמת עלות ייצור, התקנה ותרומה לעסקה"),
        "actual_profit": ("כספים", "לאמת הכנסות, עלויות ותקורות לחודש"),
        "collected": ("כספים", "להצליב קבלות ובנק"),
        "expected_collection": ("כספים", "לאמת אבני דרך חתומות ולוח גבייה"),
        "cashflow": ("כספים", "לאמת יתרת פתיחה, תקבולים והתחייבויות לפי מועד"),
        "owner_time": ("לשכה", "לתעד שעות בעלים בפועל לפי פרויקט ושבוע"),
        "conversion": ("מכירות", "לאמת מונה ומכנה באותה תקופה ובאותה קבוצת לידים"),
    }
    metrics = {}
    source_metrics = dashboard.get("metrics") or {}
    for key, (owner, action) in fields.items():
        row = source_metrics.get(key) or {}
        ref = row.get("ref", "")
        valid = bool(re.fullmatch(r"לוח בקרה!A(\d+):C\1", ref)
                     and row.get("value") and row.get("basis"))
        value = _public_text(row["value"], 200) if valid else None
        missing = not valid or bool(re.search(r"לא אומת|לא ידוע|חסר|לא נמדד|לא ניתן", value or ""))
        metrics[key] = {"recorded_value": value, "ref": ref if valid else None,
                        "state": "missing" if missing else "source_recorded_only",
                        "verified_actual": None, "owner": owner,
                        "next_action": action, "internal_due": deadline.isoformat(),
                        "weekly_target": "אסמכתה מתאימה או חסם מתועד; ללא יעד כמותי מומצא"}
    # The report has to tell the owner what to do, even when no customer
    # task is actionable. This is a projection into the existing event only,
    # not a second task queue or a claim of calendar/external execution.
    daily_actions = [{**item, "execution": "internal_review_only",
                      "calendar_status": "owner_requirement_and_readback_unverified"}
                     for item in items]
    if not daily_actions:
        # A missing financial baseline is a substantive internal task, not
        # a fabricated customer follow-up. Link to the recorded metric only.
        for metric in ("actual_profit", "cashflow", "contracts", "collected"):
            row = metrics[metric]
            if row["ref"]:
                daily_actions.append({"ref": row["ref"], "owner": row["owner"],
                    "internal_due": (today if today <= thursday else sunday + timedelta(days=7)).isoformat(),
                    "recorded_due": "לא תועד", "recorded_status": row["state"],
                    "deliverable": row["weekly_target"], "next_action": row["next_action"],
                    "execution": "internal_review_only", "outreach_authorized": False,
                    "calendar_status": "owner_requirement_and_readback_unverified"})
                break
    day_plan = {
        "status": "source_bound_internal_plan" if daily_actions else "blocked_no_source_bound_action",
        "date": today.isoformat(), "source_fingerprint": fingerprint,
        "source_version": context["source_version"], "spec_revision": spec["revision"],
        "actions": daily_actions,
        "business_execution_verified": False,
        "channel_readiness": {
            "calendar": {"status": "live_readback_unverified", "next_gate": "owner_calendar_permission_and_existing_event_readback"},
            "gmail": {"status": "live_readback_unverified", "next_gate": "server_readonly_mailbox_identity"},
            "whatsapp": {"status": "live_readback_unverified", "next_gate": "business_number_binding_and_signed_webhook"},
        },
    }
    pipeline = context.get("pipeline_counts") or {}
    review = context.get("lead_review") or {}
    pipeline_valid = (set(pipeline) == {"חדש", "מעקב", "אין מענה", "בטיפול", "הצעה נשלחה", "אחר"}
                      and all(type(v) is int and v >= 0 for v in pipeline.values())
                      and sum(pipeline.values()) == review.get("active_unclosed_records"))
    # Even numerical entries in this dashboard are only source-recorded.
    # No observation is promoted to revenue, conversion, profit or collection.
    target = source_metrics.get("monthly_profit_target") or {}
    target_matches = (str(target.get("value", "")).replace(",", "").replace(" ", "") == "100000")
    return {
        "status": "baseline_evidence_required", "as_of_date": today.isoformat(),
        "source_fingerprint": fingerprint, "source_version": context["source_version"],
        "spec_revision": spec["revision"], "reported_date": dashboard.get("reported_date"),
        "baseline_due": "2026-12-31", "intermediate_due": "2027-02-15",
        "monthly_profit_goal_ils": 100000, "goal_date": "2027-05-10",
        "dashboard_target_matches_policy": target_matches, "monthly_profit_actual_ils": None,
        "profit_gap_ils": None, "daily_priorities": items, "daily_action_plan": day_plan,
        "weekly_review": {
            "week_start": sunday.isoformat(), "week_end": thursday.isoformat(),
            "metrics": metrics, "conversion_rate": None,
            "crm_status_counts": pipeline if pipeline_valid else None,
            "crm_status_counts_scope": "unclosed_source_records_not_verified_deals",
            "activity_quota": None, "quota_reason": "נדרשים רווחיות וקיבולת מאומתות",
            "allocation": "חזרות מתוארכות וצעד קיים לפני הרחבת צבר; כספים לאימות בסיס; לשכה למדידת זמן",
            "capacity": context.get("capacity_state", "unknown"),
            "marketing_paused": context.get("marketing_paused") is not False,
            "performance_window_verified": False,
        },
        "external_execution": False, "source_write": False,
    }


def opportunity_identity(candidate):
    """Stable project identity across dates, fingerprints and repeated URLs."""
    import hashlib
    import json
    import unicodedata
    def key(value):
        return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())
    external = candidate.get("external_source_key")
    parts = ["external", external] if external else [
        "project", key(candidate.get("revenue_axis")), key(candidate.get("project_name")), key(candidate.get("city"))]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _opportunity_memory(ident):
    import uuid
    from services.business_events.runtime import tenant
    ns = "ashbel:owner-decision:public-opportunity:" + tenant()
    return ns, str(uuid.uuid5(uuid.NAMESPACE_URL, ns + ":" + ident))


def opportunity_decision_record(ident):
    from memory.memory_store import MemoryStore
    record=MemoryStore.strict_read(*_opportunity_memory(ident))
    return record[0] if record else None


def opportunity_decision(ident):
    value=opportunity_decision_record(ident)
    return value.get("decision") if value else None


def rejected_opportunities():
    """Owner's existing durable decisions, even if later scans suppress them."""
    from memory.memory_store import MemoryStore
    from services.business_events.runtime import get_event
    ns,_=_opportunity_memory("")
    results=[]
    for record in MemoryStore.strict_list(ns).values():
        if record.get("decision")!="REJECT":
            continue
        ident=record.get("opportunity_id")
        event_id=record.get("event_id")
        event=get_event(event_id) or {}
        research=(event.get("output") or {}).get("public_opportunity_research") or {}
        row=next((x for x in research.get("candidates",[]) if opportunity_identity(x)==ident),None)
        if row:
            results.append(project_candidate({**row,"opportunity_id":ident},event_id=event_id))
    return results



def record_opportunity_decision(event_id, ident, action, reason=None):
    """Only an authenticated, explicit owner selection on a stored candidate.
    No outreach, no CRM write, no new work item. Persist through existing memory.
    """
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from sqlalchemy.exc import IntegrityError
    from memory.memory_store import MemoryStore
    from services.business_events.runtime import get_event
    if action not in {"reject", "reopen"} or not re.fullmatch(r"[0-9a-f]{64}", str(ident or "")):
        raise ValueError("invalid_decision")
    event = get_event(event_id)
    output = (event or {}).get("output") or {}
    research = output.get("public_opportunity_research") or {}
    if (research.get("status") != "screened_read_only"
            or not (research.get("projection_audit") or {}).get("passed")
            or not (output.get("independent_auditor") or {}).get("passed")
            or not any(opportunity_identity(c) == ident for c in research.get("candidates", []))):
        raise ValueError("opportunity_not_verified_in_event")
    if reason is not None and (not isinstance(reason,str) or not reason.strip() or len(reason)>300):
        raise ValueError("invalid_decision_reason")
    ns, rid = _opportunity_memory(ident)
    desired = "REJECT" if action == "reject" else "REOPENED"
    for _ in range(2):
        old = MemoryStore.strict_read(ns, rid)
        if old and old[0].get("decision") == desired:
            break
        if action == "reopen" and (not old or old[0].get("decision") != "REJECT"):
            raise ValueError("opportunity_not_rejected")
        value = {"decision": desired, "opportunity_id": ident, "event_id": event_id,
                 "reason":reason.strip() if reason else "החלטת בעלים — סיבה לא נמסרה",
                 "decided_at":datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat(),
                 **({"previous_rejection":{k:old[0].get(k) for k in ("reason","decided_at","event_id")}} if action=="reopen" and old else {})}
        if old:
            if MemoryStore.strict_cas(ns, rid, old[1], value):
                break
        else:
            try:
                MemoryStore.strict_create(ns, rid, value)
                break
            except IntegrityError:
                continue
    if opportunity_decision(ident) != desired:
        raise RuntimeError("opportunity_decision_not_verified")
    return {**opportunity_decision_record(ident), "outreach_authorized": False}


def phase1_commercial_evidence(candidate, context):
    """Read the existing canonical work item, not a newly minted assessment.
    Stage 1 economics are a documented scenario, never a sale or profit.
    The source note must bind the particular opportunity and record commercial,
    legal and execution evidence. No inference from generic portfolio history.
    """
    import hashlib
    from services.business_events.departments import parse_owner_cashflow, cashflow_scenario
    name, url = candidate.get("project_name"), candidate.get("source_url")
    if context.get("capacity_state") != "confirmed" or context.get("marketing_paused"):
        return None
    matches = [a for a in context.get("actions", []) if a.get("subject") in (
        name, f"בדיקת הזדמנות — {name}", f"בדיקת היתכנות — {name}")
        and a.get("status") in {"מאומת", "בדיקת היתכנות הושלמה", "מוכן לבדיקת מנכ״ל"}
        and (a.get("evidence") or {}).get("snapshot_sha256") == context.get("snapshot_sha256")
        and re.fullmatch(r"'תור עבודה'!A[1-9]\d*:H[1-9]\d*", (a.get("evidence") or {}).get("range", ""))
        and (a.get("evidence") or {}).get("source_reference") == url]
    if len(matches) != 1:
        return None
    item = matches[0]
    note = item.get("history") or ""
    if len(note) > 4000 or (item["evidence"].get("note_sha256") != hashlib.sha256(note.encode()).hexdigest()):
        return None
    # Current, source-specific commercial facts; require the actual recorded
    # figures and unambiguous basis. These labels are not a new database.
    scenario_note = "\n".join(line for line in note.splitlines() if not line.startswith("בדוק תרחיש תזרים:"))
    fields = {}
    for label in ("מחיר מכירה", "עלות ייצור", "התקנה", "הובלה", "יתר עלויות", "רזרבה"):
        found = re.findall(r"(?:^|[;\n])\s*" + re.escape(label) + r"\s*[:=]\s*([0-9,]+)\s*₪?(?=\s*(?:[;\n]|$))", scenario_note)
        if len(found) != 1:
            return None
        fields[label] = int(found[0].replace(",", ""))
    if not re.search(r"לפני מע[״\"]מ", note) or fields["מחיר מכירה"] <= sum(v for k,v in fields.items() if k != "מחיר מכירה"):
        return None
    for label in ("תכולה", "קיבולת", "תנאי סף", "תנאי תשלום", "מסלול משפטי"):
        fact = re.search(r"(?:^|[;\n])\s*" + label + r"\s*:\s*([^;\n]+)", note)
        if not fact or len(fact.group(1).strip()) < 3 or re.search(r"לא אומת|לא ידוע|חסר|לא כשיר|לא נבדק|אסור|לא מתאים|ממתין", fact.group(1)):
            return None
    # Use the already implemented scenario gate for explicit payment order.
    flow = next((line for line in note.splitlines() if line.startswith("בדוק תרחיש תזרים:")), "")
    cash = cashflow_scenario(parse_owner_cashflow(flow))
    if cash.get("status") != "covered_in_scenario":
        return None
    return {"ref": item["evidence"]["range"], "snapshot_sha256": context["snapshot_sha256"],
            "note_sha256": item["evidence"]["note_sha256"], "source_url": url,
            "recorded_note": _public_text(note, 4000),
            "scenario_margin_ils_ex_vat": fields["מחיר מכירה"] - sum(v for k,v in fields.items() if k != "מחיר מכירה"),
            "cashflow_scenario_status": cash["status"], "verified_actual_profit": False}



def phase1_collect_evidence(candidate, context, pricing):
    """Build a preliminary commercial screen from existing live sources.

    No finished per-opportunity work note is needed. A reference price is
    usable only for the documented product scope, never as an actual quote.
    This screen authorizes an inquiry draft, not procurement or submission.
    """
    import hashlib
    axis = candidate["revenue_axis"]
    scope = candidate.get("scope_evidence") or ""
    questions = {}
    deferred = []
    def gap(role, code):
        questions.setdefault(role, []).append(code)
    # A source-invited inquiry is not a tender bid or consent for transmission.
    route = candidate.get("contact_route") or {}
    if not route.get("permission_verified") or not candidate.get("internal_review_ready"):
        gap("sales", "current_public_invitation")
    scope_ok = bool(re.search(r"חלונ|תריס|ויטרינ|דלת", scope))
    if axis == "referral_partners":
        scope_ok = bool(re.search(r"אדריכ|פיקוח בנייה|ניהול פרויקטים|קבלנ", scope))
    if not scope_ok:
        gap("sales" if axis == "referral_partners" else "engineering", "documented_product_or_partner_scope")
    tender = bool(candidate.get("verified_public_rfq"))
    if tender:
        if (re.search(r"אין לפנות|אין לקבל מסמכים|הגשת הצעות בלבד|ללא אפשרות בירור|אינה עומדת בתנאי הסף|אינה רשומה|המועד האחרון חלף", scope)
                or not re.search(r"מוזמנים לפנות|לבירורים|לקבלת מסמכים|לקבלת מסמכי|בקשת מסמכים", scope)):
            gap("sales", "tender_inquiry_restricted")
        else:
            # A document inquiry is not a bid. Do not assert eligibility.
            deferred.append("tender_documents_and_eligibility_before_bid")
    if axis != "referral_partners":
        deferred += ["exact_specification_full_cost_and_cashflow_before_commitment"]
    # Capacity must be the relevant *existing*, version-bound qualified
    # supplier record, not a generic global boolean or a new customer note.
    records = []
    manufacturers=[]
    installers=[]
    for item in context.get("actions", []):
        evidence = item.get("evidence") or {}
        note = item.get("history") or ""
        if (item.get("kind") != "supplier" or item.get("status") not in
            {"ספק כשיר", "קיבולת מאומתת", "קיבולת ספק מאומתת"}
            or item.get("disposition") in {"completed", "needs_review", "waiting"}
            or evidence.get("snapshot_sha256") != context.get("snapshot_sha256")
            or not re.fullmatch(r"'תור עבודה'!A[1-9]\d*:H[1-9]\d*", evidence.get("range", ""))
            or not evidence.get("source_reference")
            or evidence.get("note_sha256") != hashlib.sha256(note.encode()).hexdigest()
            or re.search(r"לא אומת|לא זמין|לא כשיר|חסר|ממתין|(?:כל )?הקיבולת תפוסה|אין קיבולת פנויה|אין צוות התקנה|אין אפשרות לקבל מקדמה|תשלום רק \d+ יום לאחר מסירה", note)):
            continue
        relevant = (re.search(r"בתים פרטיים|בית פרטי", note) if axis == "private_homes"
                    else re.search(r"בנייני מגורים|דירות", note) if axis == "residential_buildings"
                    else re.search(r"שותפי הפניה|אדריכלים|פיקוח בנייה|בתים פרטיים|בית פרטי|בנייני מגורים", note))
        if not relevant:
            continue
        production_only=bool(re.search(r"ייצור בלבד|ללא התקנה|לא כולל התקנה|התקנה אינה כלולה|מפעל ייצור",note))
        installation_only=bool(re.search(r"התקנה בלבד|מתקין עצמאי|צוות התקנה נפרד|קבלן התקנות",note))
        combined=bool(re.search(r"ייצור\s*(?:ו|כולל\s+)התקנה",note)) and not production_only
        if not (combined or production_only or installation_only):
            continue
        if axis == "residential_buildings":
            units = candidate.get("recorded_units")
            limits = re.findall(r"(?:עד|קיבולת)\s*(\d{1,4})\s*דירות", note)
            ranges = re.findall(r"(\d{1,4})\s*[-–־]\s*(\d{1,4})\s*דירות", note)
            if not limits and not ranges:
                continue
            if units is not None and not (any(units <= int(v) for v in limits)
                                or any(int(a) <= units <= int(b) for a,b in ranges)):
                continue
            if units is None:
                deferred.append("building_unit_count_and_capacity_before_bid")
        rec={"ref":evidence["range"],"note_sha256":evidence["note_sha256"],
             "source_reference":_public_text(evidence["source_reference"],180),
             "scope_and_terms":_public_text(note,600),"capability":"combined" if combined else "manufacturing" if production_only else "installation"}
        if combined:
            records.append(rec)
        elif production_only and not installation_only:
            manufacturers.append(rec)
        elif installation_only and not production_only:
            installers.append(rec)
    modular=next(((m,i) for m in manufacturers for i in installers
                  if m["ref"]!=i["ref"] and m["source_reference"]!=i["source_reference"]),None)
    if not records and modular:
        records.extend(modular)
        deferred.append("match_factory_installation_schedule_and_scope_before_commitment")
    if context.get("capacity_state") != "confirmed" or not records:
        gap("procurement", "verified_relevant_supplier_capacity")
        gap("operations", "installation_scope_and_capacity")
    if records:
        deferred.append("aggregate_load_before_commitment")
    # References can establish a reason to investigate, not net profitability.
    # A price gap between source quotes is explicitly *not* an estimated margin.
    refs = []
    pricing = pricing or {"status": "unavailable"}
    for ref in pricing.get("historical_references", []):
        series = ref["series"]
        if (not series or not re.search(r"(?<!\d)" + re.escape(series) + r"(?!\d)", scope)
                or ref["customer_reference_agorot"] <= ref["supplier_reference_agorot"]):
            continue
        refs.append(ref)
    portfolio = pricing.get("portfolio_references") or []
    customer = [r for r in portfolio if r.get("price_type") == "הצעת מתחרה ללקוח"]
    supply = [r for r in portfolio if r.get("price_type") in {"הצעת ספק כוללת", "הצעת קבלן כוללת", "אור זיו — ייצור בלבד לפי הבעלים"}]
    baseline = bool(customer and supply and scope_ok)
    if axis == "referral_partners":
        if re.search(r"(?:חובה|נדרש|יש לשלם).{0,30}(?:דמי הצטרפות|תשלום מראש|עמלה מראש)|יש לשלם מראש", scope) and not re.search(r"אין (?:חובה|צורך|דרישה) לשלם", scope):
            gap("sales", "referral_upfront_commitment")
        else:
            deferred.append("referral_terms_before_any_agreement")
    elif not refs and not baseline and not modular:
        gap("finance", "comparable_historical_price_reference")
    elif not refs and not baseline and modular:
        deferred.append("verify_scope_equivalent_factory_and_installer_prices_before_commitment")
    elif not refs:
        deferred.append("historical_product_portfolio_only_no_candidate_price")
    # No initial capital/commitment: verify a source-recorded payment policy.
    feasible = [r for r in records if re.search(r"מקדמה.{0,35}לפני.{0,15}(?:רכש|ייצור)", r["scope_and_terms"])
                and re.search(r"יתרה.{0,25}(?:מסירה|התקנה)", r["scope_and_terms"])]
    if modular and not all(r in feasible for r in modular):
        deferred.append("verify_combined_payment_order_and_cashflow_before_commitment")
    elif not feasible:
        gap("finance", "verified_payment_policy_and_cashflow_constraints")
    # All-in cost remains a gap unless current proof exists. For an initial
    # inquiry only, a compatible historical spread and verified capacity/terms
    # justify gathering the exact specification, not pre-approving the job.
    if axis != "referral_partners" and not refs and not baseline and not modular:
        gap("strategy", "evidence_for_economic_screening")
    actions = {
        "current_public_invitation": "לאמת הזמנה עדכנית וערוץ עסקי במקור",
        "documented_product_or_partner_scope": "לאתר תכולת מוצר/פעילות מקצועית במקור",
        "tender_inquiry_restricted": "לאתר מסלול חוקי לבירור מסמכי מכרז ללא הגשה",
        "verified_relevant_supplier_capacity": "לאתר בתור העבודה כשירות ספק המתאימה לציר",
        "installation_scope_and_capacity": "לאמת קיבולת ותכולת התקנה ברשומת הספק הקיימת",
        "referral_upfront_commitment": "לאמת תנאי הצטרפות ללא התחייבות/תשלום מראש",
        "comparable_historical_price_reference": "להשוות מפרט ותכולה מול מחירוני המקור המאומתים",
        "verified_payment_policy_and_cashflow_constraints": "לאמת תנאי רכש ותזרים בתור העבודה",
        "evidence_for_economic_screening": "להשלים ראיות כדאיות, ללא הנחת רווח",
    }
    next_steps = list(dict.fromkeys(actions[q] for gaps in questions.values() for q in gaps))
    next_action = ("; ".join(next_steps) + "; אין לפנות." if next_steps else
                   "להכין בירור מפרט ותנאים לאישור בלבד; לא התחייבות או הצעה מחייבת.")
    return {"kind": "preliminary_source_screen", "snapshot_sha256": context.get("snapshot_sha256"),
            "source_url": candidate.get("source_url"), "pricing_source": pricing.get("source"),
            "pricing_snapshot_sha256": pricing.get("snapshot_sha256"), "pricing_status": pricing["status"],
            "reconciled_quotes": pricing.get("reconciled_quotes", 0),
            "historical_references": refs[:2],
            "portfolio_references": (customer[:1] + supply[:1]) if axis != "referral_partners" else [],
            "scope_of_decision": "request_information_only", "tender_eligibility_verified": False if tender else None,
            "deferred_before_commitment": list(dict.fromkeys(deferred)),
            "supplier_evidence": records[:2] if modular else feasible[:2] or records[:2],
            "capacity_scope":"general_fit_not_reserved", "aggregate_availability_verified":False,
            "capacity_reserved":False,
            "open_questions": questions, "estimated_profit_ils": None,
            "verified_actual_profit": False, "binding_quote": False,
            "next_action": next_action}

def phase1_material_digest(candidate, spec_revision):
    """Material input only; daily re-read/version timestamps are not changes.
    A fresh current source and qualified council are still required to reuse QA.
    """
    import hashlib
    import json
    keys = ("opportunity_id", "project_name", "city", "revenue_axis", "source_url", "scope_evidence",
            "project_stage", "recorded_units", "deadline", "contact_route", "approval_draft", "owner_decision", "verified_public_rfq")
    commercial = dict(candidate.get("commercial_evidence") or {})
    for key in ("snapshot_sha256", "pricing_snapshot_sha256", "reconciled_quotes"):
        commercial.pop(key, None)
    packet = {**{k: candidate.get(k) for k in keys}, "commercial": commercial, "spec_revision": spec_revision}
    return hashlib.sha256(json.dumps(packet, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def phase1_reuse_and_prioritize(research, context, event_id):
    """Continue the same audited event/task queue across days.
    No parallel state, permission, or calls. An earlier QA receipt may be
    reused only if its material input is identical and current live evidence
    and native gates pass again. Old unsupported rows are not approval.
    """
    import datetime as dt
    from zoneinfo import ZoneInfo
    from services.business_events.runtime import tenant
    from services.storage.db import get_session
    from services.storage.models.business_event import BusinessEventModel
    from services.storage.models.task import TaskModel
    spec = (context.get("governing_spec") or {}).get("revision")
    day = context.get("as_of_date_il") or dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    candidates = [r for r in research.get("candidates", []) if r.get("phase1_decision") == "QUALIFIED"]
    wanted = {(r["opportunity_id"], phase1_material_digest(r,spec)):r for r in candidates}
    if not wanted:
        return []
    for (ident,digest), candidate in wanted.items():
        candidate.update(phase1_pending_since=day, phase1_qa_material_sha256=digest)
    receipts = {}
    with get_session() as session:
        history = (session.query(BusinessEventModel).filter(BusinessEventModel.business_id == tenant(),
                     BusinessEventModel.id != event_id, BusinessEventModel.event_type == "source.snapshot",
                     BusinessEventModel.status.in_(("analyzed", "review_required")))
                     .order_by(BusinessEventModel.created_at.desc()).limit(100).all())
        for event in history:
            out=event.output or {}
            prior=out.get("public_opportunity_research") or {}
            if (not (out.get("independent_auditor") or {}).get("passed")
                    or not (prior.get("projection_audit") or {}).get("passed")
                    or prior.get("canonical_snapshot_sha256") != out.get("source_fingerprint")
                    or prior.get("source_revision") != spec):
                continue
            for row in prior.get("candidates", []):
                ident=row.get("opportunity_id")
                key=(ident, phase1_material_digest(row,spec))
                current=wanted.get(key)
                if current is None:
                    continue
                seen=row.get("phase1_pending_since") or str(event.occurred_at)[:10]
                try:
                    seen=dt.date.fromisoformat(seen).isoformat()
                except (TypeError, ValueError):
                    continue
                if seen <= day:
                    current["phase1_pending_since"]=min(current["phase1_pending_since"],seen)
                outcome=row.get("phase1_qa_outcome")
                if (key in receipts or row.get("phase1_qa_material_sha256") != key[1]
                        or outcome not in {"approved","rejected"}):
                    continue
                tid=row.get("phase1_qa_task_id")
                original=row.get("phase1_qa_source_event_id")
                digest=row.get("phase1_qa_packet_sha256")
                if not tid or not original or not digest:
                    continue
                task=session.get(TaskModel,tid)
                qa=(task.output_data or {}) if task else {}
                from services.business_events.subscription_review import verified_subscription_task, MODE
                subscription_ok=verified_subscription_task(task,ident,key[1],digest,original,outcome=="approved")
                legacy_ok=(task and task.type=="business_event_ai_qa" and task.status=="done"
                        and task.input_data.get("event_id")==original and task.input_data.get("phase1_packet_sha256")==digest
                        and (task.input_data.get("phase1_material_digests") or {}).get(ident)==key[1]
                        and qa.get("phase1_packet_sha256")==digest and qa.get("status")=="provider_checked"
                        and qa.get("provider")=="openai" and qa.get("provider_response_id")
                        and (qa.get("phase1_candidate_verdicts") or {}).get(ident,{}).get("material_sha256")==key[1]
                        and (qa.get("phase1_candidate_verdicts") or {}).get(ident,{}).get("passed") is (outcome=="approved"))
                if not (subscription_ok or legacy_ok):
                    continue
                receipts[key]={"phase1_qa_task_id":tid,"phase1_qa_source_event_id":original,
                               "phase1_qa_packet_sha256":digest,"phase1_qa_outcome":outcome,"phase1_qa_reused":True,
                               **({"phase1_qa_mode":MODE} if subscription_ok else {})}
    ready=[]
    for key, candidate in wanted.items():
        previous=receipts.get(key)
        if not previous:
            continue
        candidate.update(previous)
        if previous["phase1_qa_outcome"]=="approved":
            candidate.update(phase1_decision="READY_FOR_APPROVAL",ready_for_approval=True,
                             approval_required=True,phase1_missing_gates=[],outreach_authorized=False)
            ready.append(candidate["opportunity_id"])
        else:
            candidate.update(phase1_decision="HOLD",ready_for_approval=False,
                             phase1_missing_gates=["professional_qa_rejected_requires_material_change"])
    return ready


def phase1_approval_packet(research, context):
    """The same evidence packet accompanies the existing bounded model QA.
    Only source-current, unique-route and commercially screened cases qualify."""
    import hashlib
    import json
    eligible = []
    def compact_commercial(value):
        # The material digest still binds the full result. Avoid repeating
        # invariant no-reservation policy in every candidate's model packet;
        # deferred aggregate-load and modular evidence remain explicit.
        out=dict(value)
        for key,constant in (("capacity_scope","general_fit_not_reserved"),("aggregate_availability_verified",False),("capacity_reserved",False)):
            if out.get(key)==constant:
                out.pop(key,None)
        if isinstance(out.get("supplier_evidence"),list):
            out["supplier_evidence"]=[{k:v for k,v in r.items() if not (k=="capability" and v=="combined")} for r in out["supplier_evidence"]]
        return out
    for row in research.get("candidates", []):
        if (row.get("phase1_decision") != "QUALIFIED" or not row.get("commercial_evidence")
                or not row.get("approval_draft") or not row.get("contact_route", {}).get("permission_verified")):
            continue
        eligible.append({**{k:row.get(k) for k in ("opportunity_id", "project_name", "city", "revenue_axis", "source_url",
            "source_sha256", "source_checked_at", "scope_evidence", "contact_route", "commercial_evidence", "approval_draft",
            "phase1_pending_since", "verified_public_rfq")}, "commercial_evidence":compact_commercial(row["commercial_evidence"]), "phase1_qa_material_sha256":phase1_material_digest(row,(context.get("governing_spec") or {}).get("revision"))})
    if not eligible:
        return None
    # One existing QA budget. Rotate channel priority by the business date,
    # include only whole evidence packets, and defer excess rather than
    # letting one large batch starve every channel or omit legal proof.
    import datetime as dt
    from zoneinfo import ZoneInfo
    order = ["private_homes", "residential_buildings", "referral_partners"]
    try:
        day = dt.date.fromisoformat(context.get("as_of_date_il") or "")
    except ValueError:
        day = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    offset = day.toordinal() % len(order)
    order = order[offset:] + order[:offset]
    groups = {axis:sorted((r for r in eligible if r["revenue_axis"] == axis),
                          key=lambda r: (r.get("phase1_pending_since") or day.isoformat(), r["opportunity_id"]))
              for axis in order}
    ordered = [groups[axis][i] for i in range(max(map(len,groups.values()),default=0))
               for axis in order if i < len(groups[axis])]
    packet = {"source_fingerprint":context.get("snapshot_sha256"),"spec_revision":context.get("governing_spec",{}).get("revision"),
              "candidates":[]}
    for candidate in ordered:
        trial = {**packet, "candidates": [*packet["candidates"], candidate]}
        if len(json.dumps(trial, ensure_ascii=False, sort_keys=True, separators=(",",":"))) <= 9000:
            packet = trial
    if not packet["candidates"]:
        return None
    packed=json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",",":"))
    return {"packet":packet,"sha256":hashlib.sha256(packed.encode()).hexdigest()}


def apply_phase1_qa(research, context, ai, event_id):
    """Promotion only on actual, persisted OpenAI QA of this exact packet.
    No additional paid invocation, transmission, or CRM lead creation."""
    packet = phase1_approval_packet(research,context)
    if not packet:
        return []
    qa=ai.get("qa") or {}
    if (type(qa.get("passed")) is not bool or qa.get("status") != "provider_checked"
            or (qa.get("passed") and ai.get("status") != "qa_verified_advice_only")
            or qa.get("phase1_packet_sha256") != packet["sha256"]
            or not qa.get("provider_response_id") or qa.get("provider")!="openai" or ai.get("source_fingerprint")!=context.get("snapshot_sha256")):
        return []
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    with get_session() as session:
        task=session.get(TaskModel,qa.get("task_id"))
        if (not task or task.type!="business_event_ai_qa" or task.status!="done"
                or task.input_data.get("event_id")!=event_id
                or task.input_data.get("phase1_packet_sha256")!=packet["sha256"]
                or task.input_data.get("phase1_material_digests")!={
                    row["opportunity_id"]:row["phase1_qa_material_sha256"] for row in packet["packet"]["candidates"]}
                or task.output_data!=qa):
            return []
    identities={r["opportunity_id"]:r["phase1_qa_material_sha256"] for r in packet["packet"]["candidates"]}
    verdicts=qa.get("phase1_candidate_verdicts") or {}
    if set(verdicts)!=set(identities) or any(
        not isinstance(verdicts[i],dict) or verdicts[i].get("material_sha256")!=d
        or type(verdicts[i].get("passed")) is not bool
        or not verdicts[i].get("reason") for i,d in identities.items()):
        return []
    ready=[]
    for candidate in research["candidates"]:
        if candidate.get("opportunity_id") not in identities:
            if candidate.get("phase1_decision") == "QUALIFIED":
                candidate["phase1_missing_gates"] = ["qa_batch_capacity_pending"]
            continue
        verdict=verdicts[candidate["opportunity_id"]]
        passed=verdict["passed"]
        # General advice failure blocks local promotion but is not a material veto of a good candidate.
        if passed and not qa["passed"]:
            candidate.update(phase1_missing_gates=["professional_qa_general_review_pending"])
            continue
        candidate.update(phase1_qa_reason=verdict["reason"],phase1_qa_material_sha256=phase1_material_digest(candidate,(context.get("governing_spec") or {}).get("revision")),
                         phase1_qa_source_event_id=event_id, phase1_qa_packet_sha256=packet["sha256"],
                         phase1_qa_outcome="approved" if passed else "rejected", phase1_qa_task_id=qa["task_id"],
                         phase1_qa_reused=False)
        if passed:
            candidate.update(phase1_decision="READY_FOR_APPROVAL",ready_for_approval=True,
                             approval_required=True,phase1_missing_gates=[],outreach_authorized=False)
            ready.append(candidate["opportunity_id"])
        else:
            candidate.update(phase1_decision="HOLD",ready_for_approval=False,
                             phase1_missing_gates=["professional_qa_rejected_requires_material_change"],outreach_authorized=False)
    return ready
