"""Persistent idempotent inbox with CAS leases, bounded retries and task traces.

Processing performs local analysis and audit. An opt-in internal CRM note uses a
compare-and-replace request and independent readback. A reclaimed lease can
repeat processing, but the same event marker cannot be appended twice.
"""
import datetime as dt
import hashlib
import json
import logging
import os
import re
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from services.storage.db import get_session
from services.storage.models.business_event import BusinessEventModel
from services.storage.models.base import new_uuid
from services.storage.models.task import TaskModel
from services.business_events.department_coordination import (
    CoordinationFailed, checkpoint_key, coordinate_native)

EVENT_TYPES = {'opportunity.discovered', 'quote.received', 'supplier.updated',
               'customer.updated', 'message.received', 'message.status', 'source.snapshot'}
MAX_ATTEMPTS = 3


def now():
    return dt.datetime.now(dt.timezone.utc)


def enabled():
    return os.getenv('ASHBEL_BUSINESS_EVENTS_ENABLED', '').lower() == 'true'


def tenant():
    return os.getenv('BUSINESS_ID', 'ashbel')


def _validate(envelope):
    if not isinstance(envelope, dict):
        raise ValueError('invalid_event')
    if envelope.get('business_id', tenant()) != tenant():
        raise ValueError('wrong_business')
    for key, limit in (('source', 120), ('source_event_id', 200), ('source_ref', 2000)):
        if not isinstance(envelope.get(key), str) or not envelope[key].strip() or len(envelope[key]) > limit:
            raise ValueError('invalid_' + key)
    if envelope.get('event_type') not in EVENT_TYPES:
        raise ValueError('invalid_event_type')
    if not isinstance(envelope.get('facts', {}), dict):
        raise ValueError('invalid_facts')
    if len(json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode()) > 65536:
        raise ValueError('event_too_large')
    try:
        stamp = dt.datetime.fromisoformat(envelope['occurred_at'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise ValueError('invalid_occurred_at') from None
    # Received time is distinct from source occurrence time; retain both.
    data = {key: envelope[key].strip() for key in ('source', 'source_event_id', 'source_ref')}
    data.update(business_id=tenant(), event_type=envelope['event_type'],
                occurred_at=stamp.astimezone(dt.timezone.utc).isoformat(), facts=envelope.get('facts', {}))
    return data


def ingest_event(envelope, *, intake_claim=False):
    data = _validate(envelope)
    fingerprint_data = {key: value for key, value in data.items() if key != 'occurred_at'}
    fingerprint = hashlib.sha256(json.dumps(fingerprint_data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if intake_claim and (data["source"], data["event_type"]) not in {
            ("canonical_lead_intake", "message.received"),
            ("canonical_phase2_registration", "opportunity.discovered"),
            ("canonical_phase2_contact_link", "message.received"),
    }:
        raise ValueError("invalid_intake_claim")
    initial_status = "write_claimed" if intake_claim else "pending"
    row = BusinessEventModel(id=new_uuid(), fingerprint=fingerprint, status=initial_status, **data)
    try:
        with get_session() as s:
            s.add(row)
            s.flush()
        return {'id': row.id, 'status': initial_status, 'duplicate': False}
    except IntegrityError:
        with get_session() as s:
            old = s.query(BusinessEventModel).filter_by(business_id=tenant(), source=data['source'], source_event_id=data['source_event_id']).one()
            if old.fingerprint != fingerprint:
                raise ValueError('source_event_conflict') from None
            return {'id': old.id, 'status': old.status, 'duplicate': True}


def get_event(event_id):
    with get_session() as s:
        row = s.query(BusinessEventModel).filter_by(id=event_id, business_id=tenant()).one_or_none()
        return _serialize(row) if row else None


def get_source_event(source, source_event_id):
    """Look up the existing durable occurrence in this tenant only."""
    with get_session() as s:
        row = s.query(BusinessEventModel).filter_by(
            business_id=tenant(), source=source, source_event_id=source_event_id).one_or_none()
        return _serialize(row) if row else None


def previous_management_snapshot(slot):
    """Read the prior persisted source receipt, never extrapolate from chat."""
    with get_session() as s:
        row = (s.query(BusinessEventModel)
               .filter(BusinessEventModel.business_id == tenant(),
                       BusinessEventModel.source == "scheduled_management",
                       BusinessEventModel.source_event_id < f"daily-plan:{slot}",
                       BusinessEventModel.source_event_id.like("daily-plan:%"),
                       BusinessEventModel.status == "analyzed")
               .order_by(BusinessEventModel.source_event_id.desc()).first())
        if row is None:
            return None
        facts = row.facts or {}
        output = row.output or {}
        if (not row.trace_id or not (output.get("independent_auditor") or {}).get("passed")
                or output.get("source_fingerprint") != facts.get("snapshot_sha256")):
            return None
        return {"event_id": row.id, "source_event_id": row.source_event_id,
                "source_version": facts.get("source_version"),
                "snapshot_sha256": facts.get("snapshot_sha256"),
                "tab_digests": facts.get("tab_digests"),
                "lead_review": facts.get("lead_review")}


def previous_verified_reconciliation(slot):
    """Bounded lookback for an actual verified internal write, not a report."""
    with get_session() as s:
        rows = (s.query(BusinessEventModel)
                .filter(BusinessEventModel.business_id == tenant(),
                        BusinessEventModel.source == "scheduled_management",
                        BusinessEventModel.source_event_id < f"daily-plan:{slot}",
                        BusinessEventModel.status == "analyzed")
                .order_by(BusinessEventModel.source_event_id.desc()).limit(45).all())
        for row in rows:
            if ((row.output or {}).get("source_writeback") or {}).get("status") == "verified":
                return (row.facts or {}).get("lead_review")
        return None


def prospecting_event_slot(event):
    """Validate the exact durable, tenant-scoped project receipt and Israel day."""
    from zoneinfo import ZoneInfo
    facts = event.get("facts") or {}
    rid = facts.get("project_request_id")
    slot = facts.get("request_slot")
    if (event.get("source") != "scheduled_management"
            or event.get("event_type") != "source.snapshot"
            or facts.get("review_scope") != "prospecting"
            or not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid)
            or event.get("source_event_id") != f"project-review:{rid}"):
        return None
    try:
        occurred = dt.datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        if (occurred.tzinfo is not None and isinstance(slot, str)
                and dt.date.fromisoformat(slot).isoformat() == slot
                and occurred.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat() == slot):
            return slot
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return None


def _public_task_history(session, slot):
    """Audited historical daily + explicitly scoped project receipts, latest first."""
    rows = (session.query(BusinessEventModel)
            .filter(BusinessEventModel.business_id == tenant(),
                    BusinessEventModel.source == "scheduled_management",
                    or_(BusinessEventModel.source_event_id.like("daily-plan:%"),
                        BusinessEventModel.source_event_id.like("project-review:%")),
                    BusinessEventModel.status.in_(("analyzed", "review_required"))))
    found = []
    for row in rows.yield_per(50):
        if row.source_event_id.startswith("daily-plan:"):
            day = row.source_event_id.removeprefix("daily-plan:")
            try:
                if dt.date.fromisoformat(day).isoformat() != day:
                    continue
            except ValueError:
                continue
        else:
            serialized = _serialize(row)
            day = prospecting_event_slot(serialized)
            # Project receipts are only eligible after the same independent
            # audited source-version/readback gate as the scheduled overview.
            from scheduler.management_review import _background_evidence
            if not day or not _background_evidence(serialized).get("qa_passed"):
                continue
        if day > slot:
            continue
        output = row.output or {}
        research = output.get("public_opportunity_research") or {}
        if (not (output.get("independent_auditor") or {}).get("passed")
                or not (research.get("projection_audit") or {}).get("passed")
                or not output.get("source_fingerprint")
                or research.get("canonical_snapshot_sha256") != output.get("source_fingerprint")):
            continue
        found.append((day, row.occurred_at, row))
    return sorted(found, key=lambda entry: (entry[0], entry[1]), reverse=True)


def latest_project_prospecting_event(slot):
    """Latest source-bound scoped receipt; not a replacement for daily-plan."""
    from scheduler.management_review import _background_evidence
    with get_session() as session:
        rows = (session.query(BusinessEventModel)
                .filter(BusinessEventModel.business_id == tenant(),
                        BusinessEventModel.source == "scheduled_management",
                        BusinessEventModel.source_event_id.like("project-review:%"),
                        BusinessEventModel.status == "analyzed")
                .order_by(BusinessEventModel.occurred_at.desc()).yield_per(50))
        for row in rows:
            event = _serialize(row)
            if (prospecting_event_slot(event) != slot
                    or not _background_evidence(event).get("qa_passed")):
                continue
            output = event.get("output") or {}
            research = output.get("public_opportunity_research") or {}
            if research.get("status") == "screened_read_only" and (
                    not (research.get("projection_audit") or {}).get("passed")
                    or research.get("canonical_snapshot_sha256") != output.get("source_fingerprint")):
                continue
            return event["id"]
    return None


def _previous_public_task_dates(slot):
    """Recover due dates from existing audited events, not a new queue."""
    with get_session() as session:
        due = {}
        for _day, _, row in _public_task_history(session, slot):
            output = row.output or {}
            for task in (output.get("ceo_decision") or {}).get("public_opportunity_tasks", []):
                try:
                    day = dt.date.fromisoformat(task["internal_due"]).isoformat()
                    if re.fullmatch(r"[0-9a-f]{64}", task["id"]) and day <= slot:
                        due[task["id"]] = min(day, due.get(task["id"], day))
                except (TypeError, ValueError, KeyError):
                    continue
        return due


def recent_events(limit=30):
    with get_session() as s:
        rows = s.query(BusinessEventModel).filter_by(business_id=tenant()).order_by(BusinessEventModel.created_at.desc()).limit(min(max(limit, 1), 100)).all()
        return [_serialize(row) for row in rows]


def _serialize(row):
    return {key: getattr(row, key) for key in ('id', 'business_id', 'source', 'source_event_id', 'event_type',
            'source_ref', 'occurred_at', 'fingerprint', 'facts', 'status', 'attempts', 'lease_until',
            'next_attempt_at', 'last_error_code', 'trace_id', 'output')}


def _claim(event_id, clock):
    stamp = clock.isoformat()
    token = new_uuid()
    with get_session() as s:
        allowed = or_(BusinessEventModel.status.in_(['pending', 'retry', 'blocked']),
                      and_(BusinessEventModel.status == 'processing', BusinessEventModel.lease_until < stamp))
        due = or_(BusinessEventModel.next_attempt_at.is_(None), BusinessEventModel.next_attempt_at <= stamp)
        count = s.execute(update(BusinessEventModel).where(
            BusinessEventModel.id == event_id, BusinessEventModel.business_id == tenant(),
            allowed, due, BusinessEventModel.attempts < MAX_ATTEMPTS,
        ).values(status='processing', lease_token=token, lease_until=(clock + dt.timedelta(minutes=5)).isoformat(),
                 attempts=BusinessEventModel.attempts + 1)).rowcount
        if count != 1:
            return None
        return token


def _finish(event_id, token, **values):
    with get_session() as s:
        return s.execute(update(BusinessEventModel).where(
            BusinessEventModel.id == event_id, BusinessEventModel.business_id == tenant(),
            BusinessEventModel.lease_token == token, BusinessEventModel.status == 'processing',
        ).values(lease_token=None, lease_until=None, **values)).rowcount == 1


def _run_role(role, event, context, trace_id, previous=None):
    from agents.base.agent_registry import agent_registry
    from services.business_events.departments import DepartmentExpert, role_contract
    agent = agent_registry.find('business_event_department', role)
    if not isinstance(agent, DepartmentExpert) or agent.role != role:
        raise RuntimeError('department_not_registered')
    # One persisted task per actual invocation, including retries, gives honest
    # execution traces without pretending repeated computation is a new event.
    task = TaskModel(id=new_uuid(), type='business_event_department', action=role, status='running',
                     agent_id=agent.agent_id, trace_id=trace_id, started_at=now().isoformat(),
                     input_data={'event_id': event['id'], 'source_ref': event['source_ref'],
                                 'context_fingerprint': context.get('snapshot_sha256'),
                                 'contract': role_contract(role),
                                 **({"phase1_round": previous["phase1_round"],
                                     "opportunity_ids": [c["opportunity_id"] for c in previous.get("phase1_candidates", [])]}
                                    if previous and "phase1_round" in previous else {}),
                                 **({'consultations': previous['consultations']}
                                    if previous and 'consultations' in previous else {})},
                     model_used='native_deterministic', risk_level=1)
    with get_session() as s:
        s.add(task)
    task.input_data = {'event': event, 'context': context, 'previous': previous or {}}
    result = agent.execute(task)
    ended_at = now().isoformat()
    with get_session() as s:
        stored = s.get(TaskModel, task.id)
        stored.status = 'done' if result.success else 'failed'
        stored.output_data = result.output
        stored.completed_at = ended_at
    if not result.success:
        raise RuntimeError('department_failed')
    return {**result.output, 'task_id': task.id, 'agent_id': agent.agent_id,
            'started_at': task.started_at, 'ended_at': ended_at,
            'input_ref': event['source_ref'], 'source_timestamp': event['occurred_at']}


def _resume_native(event, context, roles, key):
    # Reuse only a partial native checkpoint for this exact event and complete
    # source snapshot, after independent readback of every completed task.
    if not key:
        return None, {}
    saved = (event.get('output') or {}).get('coordination_checkpoint') or {}
    if (saved.get('key') != key or not saved.get('trace_id')
            or saved.get('mode') != 'native_deterministic'):
        return None, {}
    results = saved.get('completed')
    if not isinstance(results, dict) or not set(results).issubset(roles):
        return None, {}
    trace_id = saved['trace_id']
    with get_session() as s:
        for role, result in results.items():
            if not isinstance(result, dict) or not result.get('task_id'):
                return None, {}
            task = s.get(TaskModel, result['task_id'])
            if (task is None or task.trace_id != trace_id
                    or task.type != 'business_event_department'
                    or task.action != role or task.status != 'done'
                    or task.model_used != 'native_deterministic'
                    or not isinstance(task.output_data, dict)):
                return None, {}
            inputs = task.input_data or {}
            expected = {**task.output_data, 'task_id': task.id,
                        'agent_id': task.agent_id, 'started_at': task.started_at,
                        'ended_at': task.completed_at, 'input_ref': event['source_ref'],
                        'source_timestamp': event['occurred_at']}
            if (inputs.get('event_id') != event['id']
                    or inputs.get('source_ref') != event['source_ref']
                    or inputs.get('context_fingerprint') != context.get('snapshot_sha256')
                    or expected != result):
                return None, {}
    return trace_id, results


def _native_workers():
    # The dev SQLite StaticPool shares one connection. Production parallel
    # dispatch is opt-in pending PostgreSQL acceptance; only read-only tasks
    # enter this batch, and the independent auditor always runs afterwards.
    from services.storage.db import engine
    return (3 if engine.url.get_backend_name() == 'postgresql'
            and os.getenv('ASHBEL_NATIVE_PARALLEL_ENABLED', '').lower() == 'true'
            else 1)


def process_event(event_id, context=None, clock=None):
    clock = clock or now()
    token = _claim(event_id, clock)
    if not token:
        return {'id': event_id, 'status': 'not_claimed'}
    event = get_event(event_id)
    try:
        if context is None:
            from services.integrations.business_source import load_business_context
            context = load_business_context()
        if context.get('health') != 'read_ok' or not context.get('snapshot_sha256'):
            _finish(event_id, token, status='blocked', last_error_code='business_source_unavailable',
                    attempts=max(0, event['attempts'] - 1), next_attempt_at=(clock + dt.timedelta(minutes=15)).isoformat())
            return {'id': event_id, 'status': 'blocked', 'reason': 'business_source_unavailable'}
        project_discovery = False
        if event["source"] == "scheduled_management":
            spec = context.get("governing_spec") or {}
            facts = event.get("facts") or {}
            request_id = facts.get("project_request_id")
            if request_id is not None or event["source_event_id"].startswith("project-review:"):
                from scheduler.management_review import project_request_details
                try:
                    request = project_request_details(context)
                    valid_request = (isinstance(request_id, str)
                                     and request and request["request_id"] == request_id
                                     and request["review_scope"] == facts.get("review_scope", "portfolio")
                                     and event["source_event_id"] == f"project-review:{request_id}")
                except ValueError:
                    valid_request = False
                if not valid_request:
                    _finish(event_id, token, status="review_required",
                            last_error_code="project_request_not_verified", next_attempt_at=None)
                    return {"id": event_id, "status": "review_required",
                            "reason": "project_request_not_verified"}
                if facts.get("review_scope") == "prospecting":
                    from zoneinfo import ZoneInfo
                    day = clock.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat()
                    try:
                        occurred = dt.datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
                        fresh = (occurred.tzinfo is not None
                                 and occurred.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat() == day
                                 and facts.get("request_slot") == day == context.get("as_of_date_il"))
                    except (ValueError, TypeError, AttributeError):
                        fresh = False
                    if not fresh:
                        _finish(event_id, token, status="review_required",
                                last_error_code="prospecting_request_expired", next_attempt_at=None)
                        return {"id": event_id, "status": "review_required",
                                "reason": "prospecting_request_expired"}
                    project_discovery = True
            if (event["event_type"] != "source.snapshot"
                    or event["source_ref"] != context.get("spreadsheet_id")
                    or spec.get("health") != "read_ok"
                    or not spec.get("revision")
                    or facts.get("spec_revision") != spec["revision"]
                    or facts.get("snapshot_sha256") != context["snapshot_sha256"]
                    or context.get("source_freshness") != "verified_same_version"
                    or facts.get("source_version") != context.get("source_version")
                    or facts.get("tab_digests") != {
                        name: value.get("sha256")
                        for name, value in (context.get("source_coverage") or {}).items()}):
                _finish(event_id, token, status="review_required",
                        last_error_code="management_source_version_mismatch",
                        next_attempt_at=None)
                return {"id": event_id, "status": "review_required",
                        "reason": "management_source_version_mismatch"}
        from services.business_events.departments import (
            ROLES, register_department_experts, review_roles, roles_for, management_roles)
        register_department_experts()
        trace_id = new_uuid()
        event_scope = event['facts'].get('review_scope')
        selected_roles = roles_for(event['event_type'], event_scope)
        if event["source"] == "scheduled_management" and not project_discovery:
            selected_roles = management_roles(context)
        elif (event['event_type'] == 'source.snapshot'
                and event_scope in {'portfolio', 'deal', 'deal_priorities'}
                and 'review_roles' in event['facts']):
            selected_roles = review_roles(event_scope, event['facts']['review_roles'])
        coordination_key = checkpoint_key(event, context, selected_roles)
        prior_trace, resumed = _resume_native(event, context, selected_roles, coordination_key)
        if prior_trace:
            trace_id = prior_trace
        departments, coordination = coordinate_native(
            selected_roles, event, context,
            lambda role, previous: _run_role(role, event, context, trace_id, previous),
            max_workers=_native_workers(), resumed=resumed)

        from services.integrations.business_source import context_plan
        plan = context_plan(context)
        top = plan['priority_items'][0] if plan['priority_items'] else None
        decision = {'code': 'qualify_supplier' if context.get('capacity_state') != 'confirmed' else 'review_open_work',
                    'summary': plan['top_action'], 'next_action': top,
                    'executed_external_action': False, 'collected_ils': None,
                    'requires_owner_approval': False, 'execution_scope': 'internal_analysis_and_audit_only'}
        if event['event_type'] in {'customer.updated', 'quote.received', 'supplier.updated'}:
            customer_update = event['event_type'] == 'customer.updated'
            supplier_update = event['event_type'] == 'supplier.updated'
            review_code = ('review_customer_work_item' if customer_update else
                           'review_supplier_work_item' if supplier_update else 'review_quote_work_item')
            resolve_code = ('resolve_customer_work_item' if customer_update else
                            'resolve_supplier_work_item' if supplier_update else 'resolve_quote_work_item')
            subject = event['facts'].get('work_item_subject')
            matches = [item for item in context['actions'] if subject and item['subject'] == subject
                       and item.get('kind') == ('supplier' if supplier_update else 'customer')]
            if len(matches) == 1:
                item = matches[0]
                decision.update(code=review_code,
                                summary='לבדוק פנימית את האירוע ברשומה הקיימת ולשמור על מועד המעקב.',
                                next_action={'event_id': event_id, 'code': review_code,
                                             'execution': 'internal_review_only', 'work_item': item})
                if supplier_update:
                    review = {
                        'manufacturing': departments['pricing'].get('manufacturing_comparison'),
                        'installation': departments['operations'].get('installation_estimate_ils_ex_vat'),
                        'market': departments['sales'].get('market_reference_ils_ex_vat'),
                        'scenario': departments['finance'].get('scenario_ils_ex_vat'),
                    }
                    if all(review.values()):
                        decision['supplier_review'] = {**review, 'disposition': 'hold_commitment'}
                        decision['summary'] = ('להמשיך בדיקה פנימית. לפני החלטת התקשרות לאמת הצעת ייצור והתקנה בכתב, '
                                               'להשוות תכולה, לבדוק שקילות לחלופה ולחשב עלות מלאה ותזרים.')
            else:
                decision.update(code=resolve_code,
                                summary='לאמת שיוך ייחודי של האירוע לרשומה קיימת לפני פעולה.',
                                next_action={'event_id': event_id, 'code': resolve_code,
                                             'execution': 'internal_review_only'})
        elif event['event_type'] == 'source.snapshot' and event_scope == 'prospecting':
            if event["facts"].get("snapshot_sha256") != context["snapshot_sha256"]:
                raise ValueError("review_snapshot_changed")
            selection = departments["marketing"]["prospecting"]
            areas = event["facts"].get("areas", [])
            lines = [f"סיננתי {selection['records_read']} רשומות קיימות ב־CRM."
                     f" נמצאו {selection['eligible']} מועמדים לבדיקה פנימית"
                     + (f" לפי אזור: {', '.join(areas)}." if areas else ".")]
            from services.business_events.owner_decisions import _public_text
            counts = selection.get("qualification_counts") or {}
            if counts:
                lines.append(f"סינון פנימי: {counts['qualified']} עם צורך מתאים מתועד, {counts['needs_review']} לבירור, {counts['blocked']} חסומים. לא עסקאות מאומתות.")
            lines.append("סינון מקור בלבד, לא דירוג עסקאות מאומת:")
            for record in selection["candidates"]:
                stage = _public_text(record.get("stage") or "שלב לא ידוע", 70)
                work_type = _public_text(record.get("work_type") or "סוג עבודה לא תועד", 100)
                need = _public_text(record.get("recorded_need") or "", 150)
                lines.append(f"• {record['name']} · {record['area'] or record['city'] or 'אזור לא ידוע'}"
                             f" · {stage} · {work_type} ({record.get('range') or 'אסמכתה לא תועדה'})")
                if need:
                    lines.append("  בקשה רשומה: " + need)
                if record.get("qualification_reason"):
                    lines.append("  סיווג: " + record["qualification_reason"])
                if record.get("contact_aliases"):
                    lines.append("  לבדיקה פנימית: בירור זהות הערוץ המשותף ושיוך הפרויקטים פעם אחת, ללא פנייה.")
                elif re.search(r"הצעת מחיר|הצעות מחיר", need):
                    lines.append(f"  לבדיקה פנימית: לאתר בבקשת '{need}' מפרט פתחים וכמויות, לבדוק אם כבר קיימת הצעה תקפה ומה חסר להשוואה.")
                elif re.search(r"מידות|מדיד|תכניות|תוכניות|מפרט", need):
                    lines.append(f"  לבדיקה פנימית: לזהות את מסמך המידות/התוכניות האחרון עבור '{need}' ולסמן מה חסר לפני מחיר.")
                elif record.get("recorded_next_action"):
                    recorded = _public_text(record["recorded_next_action"], 100)
                    lines.append(f"  לבדיקה פנימית: לאמת את מצב הפעולה הרשומה '{recorded}' מול ההיסטוריה והמועד, בלי לבצע פנייה.")
                elif re.search(r"חלונ|ויטרינ|אלומיניום|תריס", work_type):
                    lines.append(f"  לבדיקה פנימית: לאתר אסמכתת מפרט ל־{work_type} בשלב {stage} ולוודא שהצורך עדיין פתוח.")
                else:
                    lines.append(f"  לבדיקה פנימית: לברר ברשומת המקור אם בשלב {stage} תועד צורך בחלונות או ויטרינות מעבר ל־{work_type}.")
            lines.append("לא אומתו צורך מסחרי, רווח או זכאות לפנייה. אין לבצע חיוג על סמך הסינון.")
            lines.append("איתור מחוץ ל־CRM דורש מקור חיפוש מחובר או רשימת מועמדים. "
                         "פנייה דורשת אישור נפרד.")
            decision.update(code="screen_existing_prospects", review_scope="prospecting",
                            prospecting=selection, review_message="\n".join(lines))
        elif event['event_type'] == 'source.snapshot' and event['facts'].get('review_scope') in {'portfolio', 'deal', 'deal_priorities'}:
            decision.update(_owner_review(event, context, plan))
        elif event['event_type'] == 'message.received':
            decision.update(code='review_inbound', summary=departments['sales']['summary'],
                            next_action={'event_id': event_id, 'code': 'review_inbound',
                                         'execution': 'draft_for_owner_review_only'},
                            requires_owner_approval=True)
            if event.get("source")=="canonical_whatsapp_reply":
                linked=departments["sales"].get("verified_reply_lead")
                if linked:
                    decision["next_action"]["verified_reply_lead"]=linked
                    if linked.get("reply_disposition"):
                        action = linked["reply_next_action"]
                        decision["code"] = action
                        from zoneinfo import ZoneInfo
                        due = dt.datetime.fromisoformat(event["occurred_at"]).astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat()
                        # Provider occurrence date is evidence; internal due is
                        # no earlier than the verified local source review date.
                        review_date=context.get("as_of_date_il") or due
                        due=max(due,review_date)
                        disposition=linked["reply_disposition"]
                        decision["next_action"].update(code=action, execution="internal_review_only",
                            owner="engineering" if disposition=="spec_received" else "sales",
                            reply_disposition=disposition, internal_due=due)
                        if meeting:=linked.get("meeting_evidence"):
                            from services.integrations.calendar import CalendarEvent, calendar_service
                            when=dt.datetime.fromisoformat(meeting["date"]+"T"+meeting["time"]).replace(tzinfo=ZoneInfo("Asia/Jerusalem"))
                            if when > now().astimezone(ZoneInfo("Asia/Jerusalem")):
                                draft=calendar_service.prepare_draft(CalendarEvent(
                                    title="פגישה שסוכמה עם ליד "+linked["lead_id"],date=meeting["date"],time=meeting["time"],
                                    notes="מועד שסוכם באסמכתת WhatsApp; משך 60 דקות מוצע בלבד, נדרש אישור בעלים.",
                                    lead_id=linked["lead_id"],task_id="phase2:"+linked["receipt"]))
                                decision["next_action"]["calendar_draft"]=draft
                            else:
                                decision["next_action"]["calendar_blocked_reason"]="agreed_meeting_date_elapsed"
                        elif document:=linked.get("document_evidence"):
                            decision["next_action"]["document_evidence"]=document
                            decision["next_action"]["spec_approved"]=False
                else:
                    decision["code"]="resolve_reply_receipt"
        elif event['event_type'] == 'message.status':
            decision.update(code='reconcile_provider_status', summary=departments['sales']['summary'],
                            next_action={'event_id': event_id, 'code': 'reconcile_provider_status',
                                         'execution': 'reconcile_persisted_evidence_only'})
        scenario_gate = departments.get("finance", {}).get("cashflow_scenario_gate")
        if scenario_gate:
            decision["cashflow_scenario_gate"] = scenario_gate
            decision["cashflow_commitment"] = "hold_until_verified_cashflow"
        if event["source"] == "scheduled_management":
            from services.integrations.crm_writeback import MANAGEMENT_SUBJECT
            quality = context.get("lead_review")
            target = [item for item in context["actions"]
                      if item["subject"] == MANAGEMENT_SUBJECT and item["kind"] == "internal"
                      and item["disposition"] != "completed"]
            request_id = event["facts"].get("project_request_id")
            prior = (None if request_id else
                     previous_verified_reconciliation(event["source_event_id"].split(":", 1)[1]))
            if (event["facts"].get("review_scope") == "portfolio"
                    and quality and quality == event["facts"].get("lead_review") and len(target) == 1
                    and (request_id or prior != quality)):
                decision["management_reconciliation"] = {
                    "work_item": target[0], "lead_review": quality,
                    "source_version": context["source_version"],
                    **({"project_request_id": request_id, "trace_id": trace_id,
                        "executed_roles": sorted(departments)} if request_id else {}),
                }
        if event["source"] == "scheduled_management" and event["facts"].get("review_scope") == "portfolio":
            from services.business_events.owner_decisions import goal_progress
            progress = goal_progress(context, context.get("governing_spec") or {},
                                     decision.get("priority_items") or [])
            decision["goal_progress"] = progress
            if decision.get("review_message"):
                if progress["status"] == "baseline_evidence_required":
                    decision["review_message"] += (
                        "\nיעד חודשי: 100,000 ₪; רווח בפועל ופער ליעד טרם אומתו. "
                        "סקירה שבועית נשמרה עם חסרי מקור, אחראים ומועדים פנימיים; "
                        "אין יעד פעילות כמותי או ביצוע מאומת.")
                else:
                    decision["review_message"] += "\nבקרת יעד חסומה: מקור או גרסת אפיון לא אומתו."
        auditor = _run_role('auditor', event, context, trace_id, {'departments': departments, 'ceo_decision': decision, 'trace_id': trace_id})
        # Opt-in public discovery reuses the existing scheduled event and
        # owner prospecting path. Source-screened candidates are NOT verified
        # leads; persist the exact read-only result alongside the same event.
        public_research = None
        focused_public_scan = False
        facts = event.get("facts") or {}
        scheduled_discovery = (event["source"] == "scheduled_management"
                               and not facts.get("project_request_id")
                               and context.get("as_of_date_il") == event["source_event_id"].removeprefix("daily-plan:"))
        owner_discovery = (event.get("source_ref") == "ashbelos:owner-console"
                           and event_scope == "prospecting")
        # The owner's approved source allowlist, not paid AI admission,
        # enables deterministic read-only source collection. Preserve the
        # existing scope/area gates and permit a legacy configured scan flag.
        from services.business_events.research_receipt import configured_domains
        discovery_enabled = bool(configured_domains("all")) or os.getenv("ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED", "").lower() == "true"
        if project_discovery and not auditor.get("passed"):
            public_research = {"status": "blocked", "reason": "management_audit_rejected"}
        elif project_discovery and not discovery_enabled:
            public_research = {"status": "blocked", "reason": "public_research_disabled"}
        if (auditor.get("passed") and (scheduled_discovery or owner_discovery or project_discovery)
                and discovery_enabled):
            try:
                from services.business_events.openai_responses import screen_live_opportunities
                from routing.model_router import bounded_timeout
                from zoneinfo import ZoneInfo
                if scheduled_discovery and clock.astimezone(ZoneInfo("Asia/Jerusalem")).weekday() in (4, 5):
                    public_research = {"status": "not_applicable", "reason": "non_workday"}
                else:
                    configured = [a.strip() for a in os.getenv("ASHBEL_OPPORTUNITY_AREAS", "").split(",") if a.strip()]
                    areas = configured if project_discovery else facts.get("areas") or configured
                    # Public search receives only configured public city names,
                    # never arbitrary owner text or private CRM information.
                    import unicodedata
                    def area_key(value):
                        return " ".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()
                    canonical = {area_key(a): a for a in configured}
                    outside = [a for a in areas if area_key(a) not in canonical]
                    areas = list(dict.fromkeys(canonical[area_key(a)] for a in areas if area_key(a) in canonical))
                    if outside:
                        public_research = {"status": "blocked", "reason": "public_research_requested_area_outside_configured_scope"}
                    elif not areas:
                        public_research = {"status": "blocked", "reason": "public_research_areas_not_configured"}
                    else:
                        from services.business_events.research_receipt import research_axis_for_question, configured_domains
                        axis = research_axis_for_question(facts.get("owner_question")) if owner_discovery else "all"
                        question = str(facts.get("owner_question") or "").lower() if owner_discovery else ""
                        focus = sorted((d for d in configured_domains(axis) if d in question), key=len, reverse=True)
                        focus = [d for d in focus if not any(x.endswith("." + d) for x in focus if x != d)]
                        # Explicit source-domain focus is direct and cannot
                        # pass free-form text or private facts to a provider.
                        kwargs = {"source_focus": focus[0]} if len(focus) == 1 else {}
                        focused_public_scan = bool(kwargs)
                        public_research = screen_live_opportunities(
                            context, areas, timeout=bounded_timeout(45, context.get("owner_model_deadline"), reserve=38), axis=axis, **kwargs)
            except Exception as exc:
                public_research = {"status": "blocked", "reason": type(exc).__name__}
            if public_research["status"] == "screened_read_only":
                # Existing persisted event and plan carry the same stable
                # internal review, not a second queue or CRM lead creation.
                tasks = {row["internal_task"]["id"]: row["internal_task"]
                         for row in public_research.get("candidates", [])
                         if (row.get("internal_review_ready") or row.get("draft_eligible")) and row.get("internal_task")}
                slot = context.get("as_of_date_il") if (scheduled_discovery or project_discovery) else None
                previous_dates = _previous_public_task_dates(slot) if slot and tasks else {}
                tasks = {ident: {**task, "internal_due": min(task["internal_due"],
                                     previous_dates.get(ident, task["internal_due"]))}
                         for ident, task in tasks.items()}
                from services.business_events.departments import audit_public_task_projection
                proof = audit_public_task_projection(context, public_research, list(tasks.values()), previous_dates)
                public_research["projection_audit"] = proof
                if not proof["passed"]:
                    public_research.update(status="blocked", reason="public_task_projection_unverified")
                    tasks = {}
                else:
                    # Reflect the already-audited original due date on both
                    # the owner candidate card and the one persisted task.
                    for row in public_research.get("candidates", []):
                        task_id = (row.get("internal_task") or {}).get("id")
                        if task_id in tasks:
                            row["internal_task"] = dict(tasks[task_id])
                # Use existing role dispatcher/task receipts. The first
                # round checks actual domain constraints; the second weighs
                # alternatives and independently audits, not invented economics.
                rows = [r for r in public_research.get("candidates", []) if r.get("opportunity_id")]
                if rows and proof["passed"]:
                    try:
                        from services.business_events.department_coordination import coordinate_phase1
                        from services.business_events.owner_decisions import phase1_commercial_evidence, phase1_collect_evidence
                        pricing = None
                        for row in rows:
                            if row.get("internal_review_ready") and row.get("contact_route",{}).get("permission_verified"):
                                evidence = phase1_commercial_evidence(row, context)
                                if not evidence:
                                    if pricing is None:
                                        try:
                                            from services.integrations.pricing_reference import phase1_reference_evidence
                                            pricing = phase1_reference_evidence()
                                        except Exception as exc:
                                            pricing = {"status": "unavailable", "reason": type(exc).__name__}
                                    evidence = phase1_collect_evidence(row, context, pricing)
                                row["commercial_evidence"] = evidence
                        council = coordinate_phase1(rows, lambda role, packet: _run_role(role, event, context, trace_id, packet))
                        public_research["phase1_council"] = council
                        qualified = {d["opportunity_id"]:d for d in council["decisions"] if d["decision"] == "QUALIFIED"}
                        for row in rows:
                            if row["opportunity_id"] in qualified:
                                selected = qualified[row["opportunity_id"]]
                                row["phase1_decision"] = "QUALIFIED"
                                row["approval_draft"] = selected["approval_draft"]
                                row["phase1_missing_gates"] = ["independent_professional_and_legal_qa"]
                        decision["phase1_council"] = {"status": council["status"], "decisions": council["decisions"]}
                        for row in rows:
                            evidence = row.get("commercial_evidence") or {}
                            if evidence.get("kind") != "preliminary_source_screen":
                                continue
                            task_id = (row.get("internal_task") or {}).get("id")
                            if task_id in tasks:
                                tasks[task_id]["commercial_evidence"] = evidence
                                findings = next((d for d in council["decisions"] if d["opportunity_id"] == row["opportunity_id"]), {})
                                missing = [q for gaps in findings.get("department_questions", evidence["open_questions"]).values() for q in gaps]
                                tasks[task_id]["missing_gates"] = missing or ["independent_professional_and_legal_qa"]
                                row["phase1_missing_gates"] = tasks[task_id]["missing_gates"]
                                row["next_action"] = evidence["next_action"]
                                tasks[task_id]["commercial_status"] = "preliminary_evidence_collected"
                                tasks[task_id]["next_action"] = evidence["next_action"]
                                # Preserve the original due-date provenance, with
                                # a single source-bound task and a fresh audit.
                                row["internal_task"] = dict(tasks[task_id])
                        proof = audit_public_task_projection(context, public_research, list(tasks.values()), previous_dates)
                        public_research["projection_audit"] = proof
                        if not proof["passed"]:
                            public_research.update(status="blocked", reason="enriched_task_projection_unverified")
                            tasks = {}
                    except Exception as exc:
                        public_research["phase1_council"] = {"status": "blocked", "reason": type(exc).__name__}
                        decision["phase1_council"] = {"status": "blocked"}
                decision["public_opportunity_tasks"] = list(tasks.values())
                daily = (decision.get("goal_progress") or {}).get("daily_action_plan")
                if isinstance(daily, dict) and isinstance(daily.get("actions"), list):
                    known = {row.get("id") for row in daily["actions"]}
                    daily["actions"].extend({**task, "calendar_status": "internal_only"}
                                            for ident, task in tasks.items() if ident not in known)
                # Existing canonical management work item only, behind its
                # existing opt-in writer and CAS/readback. A task is not a lead.
                if (scheduled_discovery and tasks and facts.get("review_scope") == "portfolio"
                        and quality and quality == facts.get("lead_review") and len(target) == 1):
                    if not decision.get("management_reconciliation"):
                        decision["management_reconciliation"] = {
                            "work_item": target[0], "lead_review": quality,
                            "source_version": context["source_version"], "public_tasks_only": True}
                    decision["management_reconciliation"]["public_task_projection"] = proof
            if decision.get("review_message"):
                if public_research["status"] == "screened_read_only":
                    candidates = public_research["candidates"]
                    coverage = public_research.get("revenue_axis_coverage") or {}
                    labels = {"private_homes": "בתים פרטיים", "residential_buildings": "בנייני מגורים",
                              "referral_partners": "שותפי הפניה"}
                    by_axis = "".join("\n- " + label + ": " +
                        ("אומתו מחדש " + str(coverage[axis]["candidate_count"]) + " מועמדויות ממקורות קודמים; איתור חדש חסום"
                         if coverage[axis]["status"] == "revalidated_sources_new_discovery_blocked" else
                         str(coverage[axis]["candidate_count"]) + " מועמדויות ממחקר ישיר מאומת; לא ליד או עסקה"
                         if coverage[axis]["status"] == "direct_sources_discovered" else
                         str(coverage[axis]["candidate_count"]) + " מועמדויות במאגר ציבורי, פתיחות וכפילות טרם אומתו"
                         if coverage[axis]["status"] == "structured_source_scanned" else
                         str(coverage[axis]["candidate_count"]) + " מועמדויות לבדיקה" if coverage[axis]["candidate_count"]
                         else "לא נסרק באצווה זו" if coverage[axis]["status"] == "not_searched_in_this_batch"
                         else "המחקר נחסם ולא הושלם" if coverage[axis]["status"] == "research_blocked"
                         else "לא נמצאה ראיה מתאימה באצווה זו")
                        for axis, label in labels.items() if axis in coverage)
                    decision["review_message"] += (
                        "\n\nמחקר ציבורי: " + str(len(candidates)) + " הזדמנויות פוטנציאליות (טרם אומתו כלידים)."
                        + f"\nבקשות מחיר פתוחות שאומתו במקור: {public_research.get('verified_open_rfqs', 0)}; לא עסקאות או לידים מאומתים."
                        + by_axis + "".join("\n- " + row["project_name"] + " · " + row["city"] + " · "
                                  + row["project_stage"] + " · " + row["source_url"]
                                  + "\n  " + row["next_action"]
                                  + ("\n  ערוץ עסקי לבירור בלבד: " + row["contact_route"]["source_url"]
                                     if row.get("contact_route", {}).get("status") in {"provider_consulted_route_needs_verification", "independently_verified_business_route"} else
                                     "\n  ערוץ התקשרות טרם אומת.") for row in candidates[:10])
                        + "".join("\nטיוטה פנימית " + row["project_name"] + ": " + row["approval_draft"]
                                  for row in candidates if row.get("draft_eligible") and row.get("approval_draft"))
                        + "\nלא נפתחה פנייה ולא נשמר ליד לא מאומת.")
                elif public_research["status"] == "blocked":
                    decision["review_message"] += "\nמחקר ציבורי לא הושלם: " + public_research["reason"]
        # Genuine specialists are supplementary and can never override native
        # permission/cost QA or mutate the source of truth. Each completed
        # provider invocation (including separate QA) has a durable task trace.
        ai_specialists = {'status': 'blocked_native_qa', 'specialists': {}}
        reused_ready = []
        if auditor.get("passed") and public_research and public_research.get("status") == "screened_read_only":
            from services.business_events.owner_decisions import phase1_reuse_and_prioritize
            reused_ready = phase1_reuse_and_prioritize(public_research, context, event_id)
        if auditor.get('passed'):
            try:
                from services.business_events.subscription_review import persist_pending
                ai_context = {**context, "public_opportunity_research": public_research} if public_research is not None and public_research.get("status") == "screened_read_only" else context
                if event_scope == "prospecting":
                    # Bind the exact audited shortlist, not unrelated portfolio
                    # work, to specialist and independent QA input.
                    ai_context = {**ai_context, "verified_prospecting_selection": decision.get("prospecting", {})}
                phase1_qualified = any(row.get("phase1_decision") == "QUALIFIED" for row in
                                       ((public_research or {}).get("candidates") or []))
                ai_roles = list(dict.fromkeys([*selected_roles, "sales", "finance"])) if phase1_qualified else selected_roles
                # A normal discovery event may not spend on restating empty,
                # blocked or already independently audited data. Collection
                # precedes paid brainstorming. A permanently inaccessible
                # source (remaining=0) must not starve a verified candidate.
                background_discovery = (scheduled_discovery or project_discovery) and discovery_enabled
                from services.business_events.owner_decisions import phase1_approval_packet
                exact_packet = phase1_approval_packet(public_research or {}, context) if phase1_qualified else None
                coverage = ((public_research or {}).get("revenue_axis_coverage") or {}).values()
                unvisited = any(type(c.get("remaining_url_count")) is int and c["remaining_url_count"] > 0
                                for c in coverage if isinstance(c,dict))
                if (background_discovery or focused_public_scan) and not phase1_qualified:
                    ai_specialists = {"status": "not_applicable", "reason": "direct_collection_no_new_qualified_material", "specialists": {}}
                elif background_discovery and not exact_packet:
                    ai_specialists = {"status": "not_applicable", "reason": "direct_collection_no_bounded_qa_packet", "specialists": {}}
                elif background_discovery and unvisited:
                    ai_specialists = {"status": "not_applicable", "reason": "direct_collection_pending_unvisited_sources", "specialists": {}}
                else:
                    from services.business_events.general_subscription_review import persist_general
                    general = persist_general(event,context,departments,decision,trace_id) if not exact_packet else None
                    ai_specialists = (persist_pending(event_id,public_research,context,trace_id)
                        if exact_packet else general or {"status":"not_applicable","reason":"subscription_review_no_exact_phase1_packet",
                                              "specialists":{},"railway_inference_calls":0})
            except Exception as exc:
                ai_specialists = {'status': 'unverified', 'error_code': type(exc).__name__,
                                  'specialists': {}, 'external_execution': False}
        if public_research and public_research.get("status") == "screened_read_only":
            from services.business_events.owner_decisions import apply_phase1_qa
            ready = reused_ready + apply_phase1_qa(public_research, context, ai_specialists, event_id)
            public_research["candidates"].sort(key=lambda r: (
                r.get("phase1_decision") != "READY_FOR_APPROVAL", r.get("phase1_decision") != "QUALIFIED",
                -(r.get("commercial_evidence") or {}).get("scenario_margin_ils_ex_vat", 0),
                not r.get("internal_review_ready"), -r.get("score", 0)))
            if ready:
                decision["phase1_ready_for_approval"] = ready
                if decision.get("review_message"):
                    decision["review_message"] += "\nהוכנו טיוטות שעברו בדיקה מקצועית וממתינות לאישור ממוקד; לא נשלחו."
        deliberation = ai_specialists.get('deliberation')
        if deliberation:
            # Carry the verified handoff into the existing CEO result. The
            # native decision remains authoritative and no new CEO model
            # synthesis is implied by an advice-only review.
            handoff = deliberation.get('ceo_handoff') or {}
            decision['department_deliberation'] = {
                'status': deliberation.get('status'),
                'handoff': handoff,
                'source_fingerprint': context['snapshot_sha256'],
                'open_questions': deliberation.get('open_questions', []),
                'new_ceo_model_decision': False,
            }
            proposal = deliberation.get('ceo_synthesis') or {}
            independent = ai_specialists.get('qa') or {}
            if (ai_specialists.get('status') == 'qa_verified_advice_only'
                    and deliberation.get('status') in {'qa_verified_ceo_synthesis', 'qa_verified_hold_synthesis'}
                    and proposal.get('status') == 'completed_proposal_only'
                    and proposal.get('provider_response_id') and independent.get('provider_response_id')
                    and independent.get('passed') is True and independent.get('ceo_passed') is True
                    and proposal.get('proposal_sha256') == independent.get('ceo_draft_sha256')):
                decision['department_deliberation']['new_ceo_model_decision'] = True
                decision['department_deliberation']['verified_internal_proposal'] = proposal
                if decision.get('review_message'):
                    decision['review_message'] += "\n\nהמלצת מנכ״ל לאחר דיון ובקרה (פנימית בלבד):\n" + proposal['message']
        if (ai_specialists.get('status') == 'qa_verified_advice_only'
                and decision.get('review_message')):
            advice = [
                f"{role}: {value['next_action']}"
                for role, value in ai_specialists.get('specialists', {}).items()
                if value.get('status') == 'completed_advice_only'
            ]
            if advice:
                decision['review_message'] += (
                    "\nמומחים עצמאיים (ייעוץ פנימי, ללא ביצוע): "
                    + " | ".join(advice)[:320])
        if event["facts"].get("project_request_id") and decision.get("management_reconciliation"):
            decision["management_reconciliation"]["ai_specialists_status"] = ai_specialists.get("status")
        from services.integrations.crm_writeback import write_review_note
        writeback = ({"status":"not_attempted","reason":"subscription_review_pending_no_source_mutation"}
                     if ai_specialists.get("status")=="awaiting_subscription_review" else
                     write_review_note(event, context, decision) if auditor['passed']
                     else {'status': 'not_attempted', 'reason': 'audit_rejected'})
        output = {'mode': 'native_governance_with_optional_ai_advice',
                  'ai_specialists': ai_specialists,
                  'departments': departments, 'ceo_decision': decision,
                  'coordination': coordination,
                  'independent_auditor': auditor, 'source_fingerprint': context['snapshot_sha256'],
                  'not_run_roles': [role for role in ROLES if role not in departments and role != 'auditor'],
                  'source_writeback': writeback,
                  **({'public_opportunity_research': public_research} if public_research is not None else {}),
                  'external_execution': False}
        status = 'analyzed' if auditor['passed'] and writeback['status'] != 'blocked' else 'review_required'
        committed = _finish(event_id, token, status=status, trace_id=trace_id, output=output,
                            next_attempt_at=None, last_error_code=None)
        return {'id': event_id, 'status': status if committed else 'lease_lost', 'trace_id': trace_id}
    except CoordinationFailed as exc:
        exhausted = event['attempts'] >= MAX_ATTEMPTS
        status = 'dead_letter' if exhausted else 'retry'
        partial = {**exc.checkpoint, 'trace_id': trace_id, 'key': coordination_key}
        committed = _finish(event_id, token, status=status,
                            last_error_code=exc.error_code,
                            next_attempt_at=(clock + dt.timedelta(minutes=2 ** event['attempts'])).isoformat(),
                            output={'coordination_checkpoint': partial,
                                    'external_execution': False})
        return {'id': event_id, 'status': status if committed else 'lease_lost',
                'error_code': exc.error_code}
    except Exception as exc:
        exhausted = event['attempts'] >= MAX_ATTEMPTS
        _finish(event_id, token, status='dead_letter' if exhausted else 'retry',
                last_error_code=type(exc).__name__, next_attempt_at=(clock + dt.timedelta(minutes=2 ** event['attempts'])).isoformat())
        return {'id': event_id, 'status': 'dead_letter' if exhausted else 'retry', 'error_code': type(exc).__name__}



def _owner_review(event, context, plan):
    facts = event["facts"]
    if facts.get("snapshot_sha256") != context["snapshot_sha256"]:
        raise ValueError("review_snapshot_changed")
    subject = facts.get("work_item_subject")
    if subject:
        matches = [item for item in context["actions"] if item["subject"] == subject
                   and item["disposition"] != "completed"]
        if len(matches) != 1:
            raise ValueError("review_subject_not_unique")
        item = matches[0]
        gate = {
            "waiting": "להמתין לפי התנאי הרשום בתור העבודה.",
            "future": "לשמור על מועד המעקב הרשום.",
            "blocked": "לטפל בחסם לפני קידום העסקה.",
            "needs_review": "לאמת את הנתונים החסרים לפני החלטה.",
        }.get(item["disposition"], "לקדם את הצעד המורשה הבא.")
        pilot = item.get("pilot_gate")
        status = item.get("status") or "אין סטטוס מאומת"
        if pilot and pilot["state"] != "ready_for_review":
            gate = "להמשיך בבדיקה פנימית. אין בסיס להתחייבות לפני השלמת בדיקות הרכש, ההתקנה והתזרים."
            status = {"waiting": "ממתין לנתוני רכש, התקנה ותזרים", "stopped": "נעצר לפי בקרת הפיילוט",
                      "unverified": "מצב הפיילוט טרם אומת"}[pilot["state"]]
        lines = [f"מנכ״ל AshbelOS | {subject}", f"החלטה: {gate}",
                 f"מצב מאומת: {status}",
                 f"הצעד הבא: {item['action']}"]
        if item.get("owner") or item.get("due"):
            lines.append(f"אחראי: {item.get('owner') or 'לא תועד'} | מועד: {item.get('due') or 'לא תועד'}")
        from services.business_events.lifecycle import lifecycle_for_item
        lifecycle = lifecycle_for_item(context, item)
        if lifecycle.get("status") == "qa_attested_chain_complete":
            lines.append("שער ביצוע וגבייה: שרשרת הושלמה לפי רישומי QA קנוניים; לא אימות עצמאי של מסמכים בשרת, לא הכרה חשבונאית או היתר להתחייבות.")
        else:
            lines.append("שער ביצוע וגבייה: HOLD — שלב מקור: "
                         + str(lifecycle.get("stage") or "לא זוהה") + " | שער הבא: "
                         + str(lifecycle.get("next_gate") or "לא אומת")
                         + (" | מועמד לפי עדות QA ברשומה בלבד: " + str(lifecycle["attested_candidate_stage"])
                            if lifecycle.get("attested_candidate_stage") else "")
                         + ". דיווח/עדות QA ברשומה אינם קריאה עצמאית של מסמכים; אין שחרור ייצור או הכרה בכסף.")
        lines.append("החלטה פנימית בלבד. לא נשלחה פנייה.")
        return {"code": "owner_deal_review", "summary": gate, "review_message": "\n".join(lines),
                "review_scope": "deal", "lifecycle_gate": lifecycle,
                "next_action": {"work_item": item, "execution": "internal_review_only"}}

    items = [a for a in [*context["actions"], *context.get("lead_followups", [])]
             if a["disposition"] != "completed"]
    counts = {key: sum(a["disposition"] == key for a in items) for key in
              ("actionable", "waiting", "future", "blocked", "needs_review")}
    deals_only = facts.get("review_scope") == "deal_priorities"
    lines = ["מנכ״ל AshbelOS | עסקאות לקידום" if deals_only else "מנכ״ל AshbelOS | תמונת העסק",
             f"תור עבודה: {len(items)} פתוחים. {counts['actionable']} זמינים לקידום, "
             f"{counts['waiting']} בהמתנה, {counts['future']} עתידיים, "
             f"{counts['blocked'] + counts['needs_review']} חסומים או טעוני בדיקה.",
             "גבייה ורווח בפועל טרם אומתו. סכומי הצעה אינם משמשים כגבייה."]
    from services.business_events.lifecycle import lifecycle_summary
    lifecycle = lifecycle_summary(context.get("lifecycle_by_lead"), context["snapshot_sha256"])
    if lifecycle["rows_scanned"]:
        lines.append(f"בקרת מחזור עסקאות: {lifecycle['rows_scanned']} רשומות נסרקו; "
                     f"{lifecycle['interesting_rows']} דיווחי הצעות/ראיות דורשים בדיקת שער. לא שוחררה התחייבות.")
    if deals_only:
        lines.append("שער ביצוע וגבייה: הצעדים לפי הראיות הקנוניות; שרשרת QA שלמה מסומנת ככזו, לא אימות מסמכים עצמאי או הכרה בכספים.")
        from services.integrations.business_source import context_plan
        deal_context = {**context, "actions": [item for item in items if item["kind"] == "customer"],
                        "lead_followups": []}
        plan = context_plan(deal_context)
    priorities = plan["priority_items"][:3]
    lines.extend(f"{i}. {item['subject']} — {item['action']}" for i, item in enumerate(priorities, 1))
    if plan.get("overdue_review_count"):
        lines.append(f"{plan['overdue_review_count']} מעקבים באיחור דורשים בירור פנימי; אין פנייה אוטומטית או שינוי מועד.")
    if not priorities:
        lines.append("אין עסקה עם צעד זמין לקידום לפי הנתונים המאומתים." if deals_only
                     else "אין בתור צעד שניתן לקדם כעת לפי הנתונים המאומתים.")
    if context["capacity_state"] != "confirmed":
        lines.append("יש לאמת קיבולת ספקים לפני הרחבת לידים.")
    return {"code": "owner_portfolio_review", "summary": plan["top_action"],
            "review_scope": "deal_priorities" if deals_only else "portfolio", "review_message": "\n".join(lines),
            "work_counts": counts, "priority_items": priorities,
            "lifecycle_summary": lifecycle}


def process_pending(limit=20, context=None):
    stamp = now().isoformat()
    with get_session() as s:
        s.execute(update(BusinessEventModel).where(
            BusinessEventModel.business_id == tenant(), BusinessEventModel.status == 'processing',
            BusinessEventModel.lease_until < stamp, BusinessEventModel.attempts >= MAX_ATTEMPTS,
        ).values(status='dead_letter', lease_token=None, lease_until=None, last_error_code='lease_exhausted'))
        rows = s.query(BusinessEventModel.id).filter(
            BusinessEventModel.business_id == tenant(),
            BusinessEventModel.source != "scheduled_management",
            or_(BusinessEventModel.status.in_(['pending', 'retry', 'blocked']),
                and_(BusinessEventModel.status == 'processing', BusinessEventModel.lease_until < stamp)),
            or_(BusinessEventModel.next_attempt_at.is_(None), BusinessEventModel.next_attempt_at <= stamp),
        ).order_by(BusinessEventModel.created_at).limit(min(max(limit, 1), 50)).all()
        ids = [row[0] for row in rows]
    return [process_event(event_id, context=context) for event_id in ids]


def enqueue_source_snapshot(context):
    if context.get('health') != 'read_ok' or not context.get('snapshot_sha256'):
        return None
    return ingest_event({'source': 'existing_google_crm', 'source_event_id': context['snapshot_sha256'],
                         'event_type': 'source.snapshot', 'source_ref': context.get('spreadsheet_id', 'existing_crm'),
                         'occurred_at': context['fetched_at'],
                         'facts': {'snapshot_sha256': context['snapshot_sha256'], 'lead_count': context['lead_count'],
                                   'work_count': context['work_count']}})


def _poll_source_verified(context):
    """The existing bounded CRM snapshot must be complete and stable."""
    coverage = context.get("source_coverage") or {}
    return (context.get("health") == "read_ok"
            and bool(context.get("snapshot_sha256"))
            and context.get("source_freshness") == "verified_same_version"
            and bool(context.get("source_version"))
            and set(coverage) == {"לידים", "תור עבודה", "לוח בקרה"}
            and all(item.get("sha256") and item.get("range_count")
                    for item in coverage.values()))


def poll_source_and_process(*, request_only=False):
    """Existing scheduled job: fail closed before reading or draining the inbox."""
    if not enabled():
        return {'status': 'disabled'}
    from services.integrations.governing_spec import load_governing_spec
    from services.integrations.business_source import load_business_context
    # On a scheduled run, policy must be live before any CRM work. Reuse one
    # verified policy read for the management review, rather than a second load.
    spec = load_governing_spec()
    if spec.get("health") != "read_ok" or not spec.get("revision"):
        return {"status": "blocked", "reason": "governing_spec_unavailable", "results": []}
    probe_id = None
    probe_scope = "portfolio"
    if request_only:
        from services.integrations.business_source import project_request_probe
        probe = project_request_probe()
        if probe.get("status") == "idle":
            return {"status": "skipped", "reason": "no_project_request", "results": []}
        if probe.get("status") != "request":
            return {"status": "blocked", "reason": probe.get("reason", "probe_unverified"), "results": []}
        probe_id = probe.get("request_id")
        probe_scope = probe.get("review_scope", "portfolio")
    context = load_business_context()
    if not _poll_source_verified(context):
        return {"status": "blocked", "reason": "business_source_unverified",
                "source_health": context.get("health"), "results": []}
    project_receipt = None
    # The existing CRM row is the sole request channel; this is the existing
    # followup poll, not another schedule or another queue.
    from scheduler.management_review import project_request_id, project_request_details, run_management_review
    try:
        request_id = project_request_id(context)
    except ValueError:
        request_id = None
        project_receipt = {"status": "blocked", "reason": "project_request_invalid_or_ambiguous"}
    if request_only:
        try:
            details = project_request_details(context)
        except ValueError:
            details = None
        if (not probe_id or request_id != probe_id or not details
                or details["review_scope"] != probe_scope):
            return {"status": "blocked", "reason": "project_request_changed", "results": []}
    if request_id:
        try:
            project_receipt = run_management_review(
                {**context, "governing_spec": spec}, project_request=request_id)
        except Exception as exc:
            project_receipt = {"status": "blocked", "reason": type(exc).__name__}
        # Log a bounded receipt, never CRM names, raw policy, prompts, or credentials.
        # Readback and audit are checked in run_management_review; the separate
        # claim receipt confirms that this scheduled occurrence finished.
        allowed = ("status", "reason", "event_id", "event_status", "trace_id",
                   "project_request_id", "writeback_status", "background_review_verified",
                   "qa_passed", "source_version", "spec_revision", "lead_review",
                   "executed_roles", "review_scope", "decision_code", "decision_refs",
                   "model_specialists_status", "external_execution",
                   "business_acceptance", "lifecycle_review")
        safe = {k: project_receipt[k] for k in allowed if k in project_receipt}
        safe["project_request_id"] = request_id
        logging.getLogger(__name__).warning("project_background_receipt %s",
                                             json.dumps(safe, ensure_ascii=True, sort_keys=True))
        if (project_receipt.get("status") != "already_recorded"
                and project_receipt.get("event_id")):
            from scheduler.job_claim import log_daily_aggregate
            log_daily_aggregate(context.get("as_of_date_il"), project_event_id=project_receipt["event_id"])
        if request_only:
            status = project_receipt.get("status")
            if status == "already_recorded":
                status = "skipped"
            elif status not in {"internal_verified", "review_required", "blocked"}:
                status = "review_required"
            return {"status": status, "source_health": "read_ok", "results": [],
                    "project_review": project_receipt}
        if project_receipt.get("status") != "already_recorded":
            # A completed or ambiguous F-note write could change the source;
            # never use the pre-attempt snapshot for the existing event poll.
            context = load_business_context()
            if not _poll_source_verified(context):
                return {"status": "blocked", "reason": "business_source_unverified_after_review",
                        "source_health": context.get("health"), "results": [],
                        "project_review": project_receipt}
    # No second job or inbox. This is the existing full followup sweep;
    # disabled until the explicit Stage-1 acceptance + Stage-2 activation.
    from services.integrations.stage2_progression import reconcile_pending_stage2_replies
    phase2=reconcile_pending_stage2_replies(context)
    if phase2.get("crm_write_attempted"):
        context=load_business_context()
        if not _poll_source_verified(context):
            return {"status":"blocked","reason":"business_source_unverified_after_stage2_review","results":[],
                    "phase2_reply_reconciliation":phase2}
    enqueue_source_snapshot(context)
    # Keep the existing generic event context/provider permissions unchanged.
    # Policy access here is a prerequisite, not new authorization for paid
    # owner-model calls or CRM writes on unrelated events.
    result = {'source_health': context.get('health'), 'results': process_pending(context=context)}
    if project_receipt is not None:
        result['project_review'] = project_receipt
    if phase2.get("status")!="not_activated":
        result["phase2_reply_reconciliation"]=phase2
    return result


