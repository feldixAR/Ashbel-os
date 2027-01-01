"""Native deterministic experts with inspectable task contracts, not LLM agents.

Each execute() computes a role-specific result. The auditor is a distinct expert
and checks the CEO decision against the role outputs and evidence.
"""
from agents.base.base_agent import BaseAgent
from services.execution.executor import ExecutionResult
from datetime import date, timedelta
import re

ROLES = ('sales', 'engineering', 'procurement', 'pricing', 'operations', 'finance', 'marketing',
         'strategy', 'pmo', 'knowledge', 'auditor')

CONTRACTS = {
    'sales': 'Verify contact permission and prepare the next message decision without sending.',
    'engineering': 'Check approved specification before pricing or production; never invent manufacturer formulas.',
    'procurement': 'Check supplier capacity and comparability of procurement scope, not historical selling prices.',
    'pricing': 'Compare manufacturing estimates and a reported quote on a pre-tax basis.',
    'operations': 'Check installation estimate, scope, delivery and warranty before commitment.',
    'finance': 'Separate proposals, procurement, ancillary costs and collections; unknown amounts remain null.',
    'marketing': 'Check source provenance, deduplication and contact permission before lead expansion.',
    'strategy': 'Check direct-contractor feasibility including manufacturing, installation, liability and cash flow.',
    'pmo': 'Preserve open loops, owners, dates and completion evidence.',
    'knowledge': 'Preserve event identity, source reference and source-context version.',
    'auditor': 'Independently reject unsupported CEO claims or permission/capacity/collection violations.',
}


def verified_reply_lead(event, context):
    """Re-read exact canonical receipt identity; never infer it from message text."""
    facts=event.get("facts") or {}
    marker=facts.get("reply_marker")
    lead_id=facts.get("lead_id")
    if (event.get("source")!="canonical_whatsapp_reply" or event.get("event_type")!="message.received"
            or not isinstance(marker,str) or not re.fullmatch(r"\[ashbel-wa-reply:[0-9a-f]{64}\]",marker)
            or not isinstance(lead_id,str) or not lead_id or event.get("source_event_id")!=marker):
        return None
    matches=[r for r in context.get("prospect_records",[]) if marker in r.get("reply_receipts",[])]
    if (len(matches)!=1 or matches[0].get("id")!=lead_id
            or matches[0]["reply_receipts"].count(marker)!=1
            or sum(r.get("id")==lead_id for r in context["prospect_records"])!=1):
        return None
    linked = {"lead_id":lead_id,"range":matches[0].get("range"),"receipt":marker}
    # The event facts alone are not a classification receipt. Re-read the
    # matching canonical note and its typed disposition on the same line.
    disposition = facts.get("reply_disposition")
    actions = {"opt_out":"suppress_contact","contact_hold":"suppress_contact","refused":"record_refusal_review",
        "wrong_contact":"verify_decision_maker_internally","meeting_proposed":"review_meeting_request",
        "meeting_agreed":"prepare_agreed_meeting_calendar","spec_received":"review_received_specification",
        "meeting_reported":"verify_meeting_agreement","document_reported":"review_received_attachment",
        "spec_requested":"review_document_or_quote_request","spec_reported":"verify_document_receipt",
        "needs_details":"review_requested_details","interested":"review_next_business_step"}
    if disposition:
        lines = [line for line in matches[0].get("source_history","").splitlines() if line.startswith(marker + " ")]
        if (disposition not in actions or facts.get("reply_next_action") != actions[disposition]
                or len(lines) != 1 or not re.search(r"\| disposition:" + re.escape(disposition) + r"(?:$| )", lines[0])):
            return None
        if disposition in {"opt_out","contact_hold","refused","wrong_contact"}:
            from services.integrations.verified_lead_intake import contact_suppression_state
            expected="revoked" if disposition=="opt_out" else "review_hold"
            projected="בוטלה" if expected=="revoked" else "לא לפנות עד בדיקת בעלים"
            if (contact_suppression_state(lines[0])!=expected or facts.get("contact_permission")!=expected
                    or matches[0].get("contact_permission") not in {projected,"בוטלה"}):
                return None
        if disposition == "spec_received":
            proof=facts.get("reply_document_evidence")
            if (not isinstance(proof,dict) or set(proof)!={"sha256","byte_count"}
                    or not re.fullmatch(r"[a-f0-9]{64}",str(proof.get("sha256","")))
                    or type(proof.get("byte_count")) is not int or proof["byte_count"]<1
                    or not re.search(r"\| document:" + proof["sha256"] + ":" + str(proof["byte_count"]) + r"(?:$| )",lines[0])):
                return None
            linked["document_evidence"]=proof
        if disposition == "meeting_agreed":
            proof=facts.get("reply_meeting_evidence")
            if (not isinstance(proof,dict) or set(proof)!={"date","time","proposal_sha256"}
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",str(proof.get("date","")))
                    or not re.fullmatch(r"\d{2}:\d{2}",str(proof.get("time","")))
                    or not re.fullmatch(r"[a-f0-9]{64}",str(proof.get("proposal_sha256","")))
                    or not re.search(r"\| meeting:"+re.escape(proof["date"]+"T"+proof["time"]+":"+proof["proposal_sha256"])+r"(?:$| )",lines[0])):
                return None
            linked["meeting_evidence"]=proof
        linked.update(reply_disposition=disposition, reply_next_action=actions[disposition])
    if "reply_provider_timestamp" in facts:
        stamp=facts["reply_provider_timestamp"]
        lines=[line for line in matches[0].get("source_history","").splitlines() if line.startswith(marker + " ")]
        if (type(stamp) is not int or not 0 < stamp < 4102444800 or len(lines)!=1
                or not re.search(r"\| receipt_timestamp:"+str(stamp)+r"(?:$| )",lines[0])):
            return None
        linked["provider_timestamp"]=stamp
    return linked


def role_contract(role):
    return {'role': role, 'task': CONTRACTS[role], 'mode': 'native_deterministic',
            'sources': ['event source_ref and immutable facts', 'existing business-source adapter context'],
            'permissions': {'external_send': False, 'spend': False, 'source_write': False},
            'expected_output': 'action/no_change/missing_data with evidence and explicit gaps',
            'success_criteria': ['source provenance retained', 'unknown facts not promoted',
                                 'no external side effect', 'actual execution trace persisted']}


def roles_for(event_type, review_scope=None):
    if event_type == "source.snapshot" and review_scope == "prospecting":
        return ["marketing", "sales", "knowledge"]
    roles = {'pmo', 'knowledge', 'finance', 'strategy'}
    if event_type in {'customer.updated', 'opportunity.discovered', 'message.received', 'message.status'}:
        roles.add('sales')
    if event_type in {'quote.received', 'supplier.updated'}:
        roles.update(('sales', 'engineering', 'procurement', 'pricing', 'operations'))
    if event_type == 'opportunity.discovered':
        roles.add('marketing')
    if event_type == 'source.snapshot':
        roles.update(ROLES[:-1])
    return [role for role in ROLES[:-1] if role in roles]


def review_roles(scope, requested):
    """Choose real domain experts by business purpose, not by keyword-only routes.

    Portfolio: sales and finance review pipeline quality and money separately.
    Deal: sales, finance and delivery assess an active opportunity.
    Work-list view: knowledge and PMO suffice unless explicitly requested.
    The independent auditor is appended by the runtime, never requested here.
    """
    required = {"pmo", "knowledge"}
    if scope in {"deal", "deal_priorities"}:
        required.update({"sales", "finance", "operations"})
    elif scope == "portfolio":
        required.update({"sales", "finance"})
    return [role for role in ROLES[:-1] if role in required or role in requested]


def management_roles(context):
    """Select departments from the verified portfolio and highest priority work.

    An open supplier task needs the whole procurement chain, not merely sales
    and finance. Readiness checks do not authorize outreach or commitment.
    """
    from services.integrations.business_source import context_plan
    roles = {"sales", "finance", "pmo", "knowledge"}
    items = context_plan(context, limit=3)["priority_items"]
    if any(item.get("kind") == "supplier" for item in items):
        roles.update(("engineering", "procurement", "pricing", "operations", "strategy"))
    if any(item.get("kind") == "customer" for item in items):
        roles.add("operations")
    if context.get("marketing_paused"):
        roles.add("marketing")  # internal hold verification, not demand generation
    return [role for role in ROLES[:-1] if role in roles]


def supplier_prices(event):
    if event['event_type'] != 'supplier.updated':
        return {}
    prices = event.get('facts', {}).get('prices_ils_ex_vat')
    if not isinstance(prices, dict):
        return {}
    fields = ('manufacturing_oral', 'opening', 'manufacturing_estimate',
              'installation_low', 'installation_high', 'scenario_sale', 'market_quote', 'market_floor')
    return {field: prices[field] for field in fields
            if type(prices.get(field)) is int and 0 < prices[field] <= 100_000_000}


def cashflow_scenario(scenario):
    """Internal 13-week payment-order test, in integer agorot.

    It is a gate on supplied scenario data, not a second financial source or
    verified forecast. Conservative same-day debits precede credits unless
    actual collection is independently established elsewhere.
    """
    try:
        if not isinstance(scenario, dict):
            raise ValueError
        start = date.fromisoformat(scenario["start_date"])
        opening = scenario["opening_balance_agorot"]
        reserve = scenario["reserve_agorot"]
        flows = scenario["flows"]
        if (type(opening) is not int or type(reserve) is not int or reserve < 0
                or abs(opening) > 10_000_000_000 or reserve > 10_000_000_000
                or not isinstance(flows, list) or not 1 <= len(flows) <= 200):
            raise ValueError
        entries = []
        for flow in flows:
            day, amount = date.fromisoformat(flow["date"]), flow["amount_agorot"]
            if (not start <= day < start + timedelta(weeks=13)
                    or type(amount) is not int or not 0 < abs(amount) <= 10_000_000_000):
                raise ValueError
            entries.append((day, amount))
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"status": "invalid_or_incomplete", "mode": "scenario_only"}
    entries.sort()  # date, then negative amounts first
    balance = minimum = opening
    first_failure = start.isoformat() if opening < 0 else None
    funding_gap = reserve - opening if opening < 0 else 0
    weekly = []
    cursor = 0
    for week in range(13):
        end = start + timedelta(weeks=week + 1)
        while cursor < len(entries) and entries[cursor][0] < end:
            day, amount = entries[cursor]
            balance += amount
            minimum = min(minimum, balance)
            if balance < 0 or (amount < 0 and balance < reserve):
                funding_gap = max(funding_gap, reserve - balance)
                if first_failure is None:
                    first_failure = day.isoformat()
            cursor += 1
        weekly.append(balance)
    return {"status": "blocked_funding_gap" if first_failure else "covered_in_scenario",
            "mode": "scenario_only", "weekly_closing_agorot": weekly,
            "minimum_balance_agorot": minimum, "closing_balance_agorot": balance,
            "first_shortfall_date": first_failure,
            "funding_gap_agorot": funding_gap,
            "verified_forecast": False}


# Explicit scenario inputs in owner chat. This is a narrow read-only tool,
# not the general conversation parser or a second cashflow calculation.
_CASHFLOW_PREFIX = re.compile(r"^(?:בדוק|חשב) (?:תרחיש תזרים|תזרים תרחישי)\s*:\s*")
_CF_MONEY = r"(?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?"
_CF_DATE = r"\d{4}-\d{2}-\d{2}"
_CF_FIELD = re.compile(r"(יתרת פתיחה|רזרבה)\s*[:=]?\s*(₪?\s*-?" + _CF_MONEY + r")\s*₪?")
_CF_FLOW = re.compile(r'(תקבול|תשלום|תשלום מע[״"]מ)\s+(' + _CF_DATE + r")\s*[:=]?\s*₪?\s*(" + _CF_MONEY + r")\s*₪?")


def owner_cashflow_requested(message):
    return isinstance(message, str) and bool(_CASHFLOW_PREFIX.match(message.strip()))


def _cash_agorot(value):
    from decimal import Decimal
    return int(Decimal(value.replace(",", "").replace("₪", "").strip()) * 100)


def parse_owner_cashflow(message):
    """Extract only explicit gross amounts and dates; refuse ambiguous clauses.

    Input is a hypothetical list, never proof of receipts, supplier quotes,
    VAT settlement or that all liabilities were provided.
    """
    if not owner_cashflow_requested(message) or len(message) > 6000:
        return None
    fields, flows, vat_basis = {}, [], False
    body = _CASHFLOW_PREFIX.sub("", message.strip(), count=1)
    try:
        for clause in re.split(r"[;\n]+", body):
            clause = clause.strip()
            if not clause:
                continue
            if clause == "סכומים כולל מע״מ":
                if vat_basis:
                    return None
                vat_basis = True
                continue
            start = re.fullmatch(r"התחלה\s*[:=]?\s*(" + _CF_DATE + r")", clause)
            if start:
                if "start_date" in fields:
                    return None
                fields["start_date"] = start.group(1)
                continue
            amount = _CF_FIELD.fullmatch(clause)
            if amount:
                key = "opening_balance_agorot" if amount.group(1) == "יתרת פתיחה" else "reserve_agorot"
                if key in fields:
                    return None
                fields[key] = _cash_agorot(amount.group(2))
                continue
            flow = _CF_FLOW.fullmatch(clause)
            if not flow:
                return None
            kind, day, number = flow.groups()
            signed = _cash_agorot(number) * (1 if kind == "תקבול" else -1)
            entry = {"date": day, "amount_agorot": signed}
            # Ambiguous repeated clauses must not double a payment or receipt.
            if entry in flows:
                return None
            flows.append(entry)
        if (not vat_basis or set(fields) != {"start_date", "opening_balance_agorot", "reserve_agorot"}
                or not any(f["amount_agorot"] > 0 for f in flows)
                or not any(f["amount_agorot"] < 0 for f in flows)):
            return None
        return {**fields, "flows": flows}
    except (ValueError, ArithmeticError, OverflowError):
        return None


class DepartmentExpert(BaseAgent):
    version = 1

    def __init__(self, role):
        if role not in ROLES:
            raise ValueError('unknown_department')
        self.role = self.department = role
        self.agent_id = 'native_business_' + role + '_v1'
        self.name = 'Native business ' + role

    def can_handle(self, task_type, action):
        return task_type == 'business_event_department' and action == self.role

    def execute(self, task):
        try:
            data = task.input_data
            event, context = data['event'], data['context']
            result = self.analyze(event, context, data.get('previous', {}))
            return ExecutionResult(success=True, message=result['summary'], output=result)
        except Exception as exc:
            return ExecutionResult(success=False, message='department_execution_failed',
                                   output={'error_code': type(exc).__name__, 'mode': 'native_deterministic'})

    def analyze(self, event, context, previous):
        facts = event.get('facts', {})
        evidence = {'event_id': event['id'], 'source_ref': event['source_ref'],
                    'source_fingerprint': event['fingerprint'],
                    'context_fingerprint': context.get('snapshot_sha256'),
                    'source_ranges': context.get('source_ranges', [])}
        result = {'department': self.role, 'mode': 'native_deterministic',
                  'status': 'no_change', 'summary': 'אין שינוי מהותי בתחום זה.',
                  'actions': [], 'missing': [], 'evidence': evidence,
                  'permissions': {'external_send': False, 'spend': False, 'source_write': False}}
        def action(summary, code, **extra):
            result.update(status='action', summary=summary)
            result['actions'].append({'code': code, 'requires_owner_approval': False, **extra})
        def missing(summary, *fields):
            result.update(status='missing_data', summary=summary, missing=list(fields))
        if previous.get("phase1_round") in (1, 2):
            return phase1_finding(self.role, result, context, previous)
        prices = supplier_prices(event)
        if self.role == 'sales':
            if event['event_type'] == 'supplier.updated':
                if all(key in prices for key in ('scenario_sale', 'market_quote', 'market_floor')):
                    result['market_reference_ils_ex_vat'] = {key: prices[key]
                        for key in ('scenario_sale', 'market_quote', 'market_floor')}
                    action('להשוות מחירי מכירה על תכולה זהה לפני שינוי הצעה ללקוח.',
                           'compare_like_for_like', execution='internal_preparation_only')
                else:
                    missing('נדרשים מחיר מכירה לתרחיש ומחירי השוואה.', 'market_references')
            elif event['event_type'] == 'message.status':
                action('לתעד תשובת ספק שירות כהתקבל מידע, ללא המצאת מסירה.', 'reconcile_provider_status', execution='proposal_only')
            elif event['event_type'] == 'message.received':
                if event.get("source")=="canonical_whatsapp_reply":
                    linked=verified_reply_lead(event,context)
                    if not linked:
                        missing("לא נמצאה אסמכתת התשובה בליד הקנוני; נדרש בירור.","canonical_reply_receipt")
                    else:
                        result["verified_reply_lead"]=linked
                        action("לבדוק את תשובת הלקוח בשורת הליד ולהכין צעד לאישור בלבד.",
                               "review_inbound",execution="proposal_only")
                else:
                    action('לסווג תשובה נכנסת ולהכין תגובה לאישור, ללא שליחה אוטומטית.', 'review_inbound', execution='proposal_only')
            elif facts.get('contact_permission') != 'specific_consent_verified':
                missing('אין הרשאה ספציפית מאומתת לפנייה; אפשר להכין טיוטה בלבד.', 'contact_permission')
            else:
                action('להכין פנייה אישית לאישור ספציפי לנמען ולנוסח.', 'draft_for_specific_approval', execution='proposal_only')
        elif self.role == 'engineering':
            if facts.get('specification_approved') is not True:
                missing('נדרש מפרט מאושר לפני תמחור מתקדם או ייצור.', 'approved_specification')
                if event['event_type'] == 'supplier.updated':
                    action('לבדוק שקילות חלופה לסדרה מורכבת לפי מידות, פרזול, ביצועים ואחריות.',
                           'check_system_equivalence', execution='internal_preparation_only')
            else:
                action('להשוות מפרט מאושר לשורות הצעת מקור; אין נוסחת ייצור אוטומטית.', 'source_quote_review', execution='proposal_only')
        elif self.role == 'procurement':
            if 'manufacturing_oral' in prices:
                result['oral_manufacturing_ils_ex_vat'] = prices['manufacturing_oral']
                action('לאמת הצעת ייצור בכתב על אותו מפרט ולברר הובלה, זמינות ואחריות.',
                       'verify_written_supplier_quote', execution='internal_preparation_only')
            elif context.get('capacity_state') != 'confirmed':
                action('להכשיר ספק ייצור וקיבולת; קשר חיצוני והעברת חומר דורשים אישור.', 'qualify_supplier', execution='internal_preparation_only')
            else:
                action('להשוות הצעות רכש על מפרט זהה, תכולה ותנאי אחריות.', 'compare_verified_purchase_quotes', execution='proposal_only')
        elif self.role == 'pricing':
            keys = ('manufacturing_oral', 'opening', 'manufacturing_estimate')
            if all(key in prices for key in keys):
                oral, opening, estimate = (prices[key] for key in keys)
                result['manufacturing_comparison'] = {
                    'oral_ils_ex_vat': oral, 'opening_ils_ex_vat': opening,
                    'estimate_ils_ex_vat': estimate, 'opening_reduction_ils': opening - oral,
                    'estimate_gap_pct': round(100 * (estimate - oral) / estimate, 1),
                    'calibration_ratio_only': round(oral / estimate, 3),
                }
                action('לשמור את היחס לכיול פנימי בלבד עד להשוואות נוספות.',
                       'record_calibration_sample', execution='internal_preparation_only')
            else:
                missing('נדרשים מחיר פתיחה, מחיר שדווח ואומדן מחירון.', 'manufacturing_comparison')
        elif self.role == 'operations':
            low, high = prices.get('installation_low'), prices.get('installation_high')
            if low is not None and high is not None and low <= high:
                result['installation_estimate_ils_ex_vat'] = [low, high]
                action('לאמת הצעת התקנה ותכולת מדידה, פריקה, איטום, גמר ואחריות.',
                       'verify_installation_scope', execution='internal_preparation_only')
            else:
                missing('נדרש טווח התקנה תקין.', 'installation_estimate')
        elif self.role == 'finance':
            # Sales prices, proposed commissions and ready-for-proposal flags never
            # become contractor procurement costs or collections.
            missing('אין להכיר גבייה או רווח מאומת מתוך הצעה; נדרשות עלויות רכש ואסמכתאות.',
                    'verified_purchase_costs', 'ancillary_costs', 'payment_terms', 'collection_evidence')
            result['financial_truth'] = {'collected_ils': None, 'verified_contractor_profit_ils': None}
            if "cashflow_scenario" in facts:
                result["cashflow_scenario_gate"] = cashflow_scenario(facts["cashflow_scenario"])
            keys = ('manufacturing_oral', 'installation_low', 'installation_high', 'scenario_sale')
            if all(key in prices for key in keys):
                oral, low, high, sale = (prices[key] for key in keys)
                if low <= high:
                    result['scenario_ils_ex_vat'] = {
                        'manufacturing_plus_installation': [oral + low, oral + high],
                        'gap_before_other_costs': [sale - oral - high, sale - oral - low],
                    }
        elif self.role == 'marketing':
            if facts.get("review_scope") == "prospecting" and event["event_type"] == "source.snapshot":
                from engines.lead_acquisition_engine import screen_existing_prospects
                result["prospecting"] = screen_existing_prospects(
                    context.get("prospect_records", []), facts.get("areas", []))
                action("סינון מועמדים קיימים לפי נתוני CRM.", "screen_existing_prospects",
                       execution="internal_preparation_only")
            elif context.get('marketing_paused'):
                missing('שיווק יזום מושהה לפי הרשומה החיה; אין להרחיב פניות.', 'marketing_release')
            elif context.get('capacity_state') != 'confirmed':
                missing('אפשר לחקור הזדמנויות; אין להרחיב פניות לפני אימות קיבולת והרשאה.', 'supplier_capacity', 'contact_permission')
            else:
                action('לבדוק הזדמנות מול המאגר הקיים לפי מקור ומזהים לפני קליטה.', 'deduplicate_external_opportunity', execution='proposal_only')
        elif self.role == 'strategy':
            action('לקדם מודל קבלן ראשי רק על בסיס רכש, התקנה, אחריות ותזרים מאומתים.', 'contractor_feasibility_gate', execution='internal_preparation_only')
            result['business_model'] = 'direct_contractor_with_separate_manufacturing_and_installation'
        elif self.role == 'pmo':
            action('לשמר מעקבים וראיות עד תוצאה; אין לסגור משימות עקב יצירת דוח.', 'maintain_open_loops', execution='internal_preparation_only')
            result['open_loop_count'] = len([a for a in context.get('actions', []) if a.get('disposition') != 'completed'])
        elif self.role == 'knowledge':
            action('נשמרו מקור, גרסה וטביעת תוכן לאירוע ולתוצאות המחלקות.', 'preserve_provenance', execution='persisted_event_audit')
        elif self.role == 'auditor':
            violations = []
            decision = previous.get('ceo_decision', {})
            departments = previous.get('departments', {})
            if not evidence['source_ref'] or not evidence['context_fingerprint']:
                violations.append('missing_provenance')
            if any(d.get('mode') != 'native_deterministic' for d in departments.values()):
                violations.append('unproven_agent_mode')
            if event.get('source') == 'scheduled_management':
                expected_roles = management_roles(context)
                if facts.get("review_scope") == "prospecting" and facts.get("project_request_id"):
                    expected_roles = roles_for(event["event_type"], "prospecting")
                if set(departments) != set(expected_roles):
                    violations.append('management_role_coverage_mismatch')
            elif event['event_type'] == 'quote.received':
                if not set(roles_for(event['event_type'])).issubset(departments):
                    violations.append('quote_role_coverage_mismatch')
            if (context.get('capacity_state') != 'confirmed' or context.get('marketing_paused')) and decision.get('code') == 'expand_outreach':
                violations.append('capacity_gate_bypassed')
            if event.get("source")=="canonical_whatsapp_reply":
                linked=verified_reply_lead(event,context)
                if (not linked or departments.get("sales",{}).get("verified_reply_lead")!=linked
                        or decision.get("next_action",{}).get("verified_reply_lead")!=linked
                        or decision.get("requires_owner_approval") is not True):
                    violations.append("canonical_reply_receipt_unverified")
                elif linked.get("reply_disposition") and (
                        decision.get("next_action",{}).get("code") != linked.get("reply_next_action")
                        or decision.get("next_action",{}).get("execution") != "internal_review_only"
                        or decision.get("next_action",{}).get("owner") != ("engineering" if linked.get("reply_disposition")=="spec_received" else "sales")
                        or not decision.get("next_action",{}).get("internal_due")
                        or decision.get("next_action",{}).get("reply_disposition") != linked.get("reply_disposition")):
                    violations.append("canonical_reply_disposition_not_preserved")
                if linked:
                    meeting=linked.get("meeting_evidence")
                    calendar=decision.get("next_action",{}).get("calendar_draft")
                    if calendar and (not meeting or calendar.get("meeting_date")!=meeting["date"]
                            or calendar.get("meeting_time")!=meeting["time"] or calendar.get("event_created") is not False
                            or calendar.get("needs_approval") is not True):
                        violations.append("canonical_meeting_agreement_unverified")
            if decision.get('executed_external_action') is not False:
                violations.append('external_execution_not_proven')
            if decision.get('collected_ils') is not None:
                violations.append('unproven_collection')
            scenario_gate = departments.get("finance", {}).get("cashflow_scenario_gate")
            if scenario_gate and (
                    decision.get("cashflow_scenario_gate") != scenario_gate
                    or decision.get("cashflow_commitment") != "hold_until_verified_cashflow"):
                violations.append("cashflow_scenario_not_preserved")
            review = decision.get('supplier_review')
            if review and (not all(role in departments for role in roles_for(event['event_type']))
                           or review.get('disposition') != 'hold_commitment'
                           or departments['finance']['financial_truth']['verified_contractor_profit_ils'] is not None):
                violations.append('unverified_supplier_commitment')
            if reconciliation := decision.get("management_reconciliation"):
                from services.integrations.crm_writeback import MANAGEMENT_SUBJECT
                target = reconciliation.get("work_item")
                matches = [item for item in context["actions"]
                           if item["subject"] == MANAGEMENT_SUBJECT and item["kind"] == "internal"
                           and item["disposition"] != "completed"]
                if (event["source"] != "scheduled_management" or matches != [target]
                        or reconciliation.get("lead_review") != context.get("lead_review")
                        or reconciliation.get("source_version") != context.get("source_version")):
                    violations.append("management_reconciliation_mismatch")
                request_id = facts.get("project_request_id")
                if request_id and (reconciliation.get("project_request_id") != request_id
                                   or reconciliation.get("executed_roles") != sorted(departments)
                                   or reconciliation.get("trace_id") != previous.get("trace_id")
                                   or any(not item.get("task_id") for item in departments.values())):
                    violations.append("project_review_trace_mismatch")
            if event.get("source") == "scheduled_management" and facts.get("review_scope") == "portfolio":
                from services.business_events.owner_decisions import goal_progress
                expected_progress = goal_progress(context, context.get("governing_spec") or {},
                                                  decision.get("priority_items") or [])
                if decision.get("goal_progress") != expected_progress:
                    violations.append("goal_progress_evidence_mismatch")
            if facts.get('project_request_id') and (decision.get('review_scope') != facts.get('review_scope', 'portfolio')
                                                     or any(not item.get('task_id') for item in departments.values())):
                violations.append('project_review_decision_trace_mismatch')
            if decision.get("review_scope") == "deal":
                from services.business_events.lifecycle import lifecycle_for_item
                lifecycle = decision.get("lifecycle_gate")
                item = (decision.get("next_action") or {}).get("work_item") or {}
                if (lifecycle != lifecycle_for_item(context, item)
                        or lifecycle.get("collected_ils") is not None
                        or lifecycle.get("verified_contractor_profit_ils") is not None
                        or lifecycle.get("source_write") is not False
                        or lifecycle.get("external_execution") is not False):
                    violations.append("unverified_lifecycle_promotion")
            if decision.get("review_scope") in {"portfolio", "deal_priorities"}:
                from services.business_events.lifecycle import lifecycle_summary
                if decision.get("lifecycle_summary") != lifecycle_summary(
                        context.get("lifecycle_by_lead"), context.get("snapshot_sha256")):
                    violations.append("lifecycle_summary_mismatch")
            if decision.get('review_scope') in {'portfolio', 'deal_priorities'}:
                work = [item for item in [*context['actions'], *context.get('lead_followups', [])]
                        if item['disposition'] != 'completed']
                expected = {status: sum(item['disposition'] == status for item in work)
                            for status in ('actionable', 'waiting', 'future', 'blocked', 'needs_review')}
                priorities = decision.get('priority_items') or []
                if decision.get('work_counts') != expected or sum(expected.values()) != len(work):
                    violations.append('work_counts_mismatch')
                if len(priorities) > 3 or any(item not in work or item['disposition'] != 'actionable'
                                              or item.get('blocked_reasons')
                                              or (facts.get('review_scope') == 'deal_priorities' and item['kind'] != 'customer')
                                              for item in priorities):
                    violations.append('unverified_priorities')
            elif decision.get("review_scope") == "prospecting":
                prospecting = decision.get("prospecting") or {}
                known = {record["id"]: record for record in context.get("prospect_records", [])}
                selected = prospecting.get("candidates", [])
                from engines.lead_acquisition_engine import screen_existing_prospects
                expected = screen_existing_prospects(context.get("prospect_records", []), facts.get("areas", []))
                if (prospecting != expected
                        or prospecting != departments.get("marketing", {}).get("prospecting")
                        or prospecting.get("records_read") != len(known) or len(selected) > 3
                        or prospecting.get("external_search") is not False
                        or prospecting.get("outreach_authorized") is not False
                        or any(record["id"] not in known for record in selected)):
                    violations.append("unverified_prospecting")
            elif decision.get('review_scope') == 'deal':
                action = decision.get('next_action') or {}
                item = action.get('work_item') or {}
                if (action.get('execution') != 'internal_review_only' or item not in context['actions']
                        or item.get('subject') != facts.get('work_item_subject')):
                    violations.append('unverified_deal')
            if not departments or any(not d.get('evidence') for d in departments.values()):
                violations.append('missing_department_evidence')
            result.update(status='action' if violations else 'no_change',
                          summary='נמצאו הפרות המחייבות חסימה.' if violations else 'ההכרעה עומדת בשערי מקור, הרשאה וכסף.',
                          passed=not violations, violations=violations)
        return result


def phase1_finding(role, result, context, previous):
    """Actual domain review of the same source-bound opportunity packet.
    Deterministic checks cannot substitute for professional model judgment
    or create missing commercial/legal evidence.
    """
    rows = previous.get("phase1_candidates") or []
    round_number = previous["phase1_round"]
    if round_number == 2:
        from services.business_events.department_coordination import phase1_roles
        first = previous.get("phase1_first_round") or {}
        responses = previous.get("phase1_responses") or {}
        def finding(packet, ident):
            return next((v for v in packet.get("phase1_findings", []) if v.get("opportunity_id") == ident), {})
        expected = {r["opportunity_id"] for r in rows}
        def receipts_valid(packets, roles):
            return set(packets) == set(roles) and all(
                f.get("task_id") and f.get("evidence", {}).get("context_fingerprint") == context.get("snapshot_sha256")
                and {v.get("opportunity_id") for v in f.get("phase1_findings", [])} == expected
                for f in packets.values())
        if previous.get("phase1_response_role") == role:
            peers = {"sales": ("marketing", "engineering", "finance"),
                     "finance": ("procurement", "operations"),
                     "operations": ("engineering", "procurement")}[role]
            findings = []
            for row in rows:
                ident = row["opportunity_id"]
                own = finding(first.get(role, {}), ident)
                relevant = [p for p in peers if p in first]
                peer_gaps = {p: finding(first[p], ident).get("open_questions", ["missing_peer_finding"]) for p in relevant}
                own_gaps = list(own.get("open_questions", ["missing_role_finding"]))
                commercial = row.get("commercial_evidence") or {}
                deferred = commercial.get("deferred_before_commitment", [])
                body = None
                if role == "sales":
                    # Receiving engineering/finance/marketing input changes
                    # the request itself, not the permissions of the sender.
                    if not own_gaps and not any(peer_gaps.values()) and row.get("contact_route", {}).get("permission_verified") and row.get("project_name") and row.get("city"):
                        from skills.outreach_intelligence import draft_project_interest, draft_referral_interest
                        if row["revenue_axis"] == "referral_partners":
                            body = draft_referral_interest(row["project_name"], row["city"],
                                clarification="נשמח להבין את סוגי הפרויקטים, דרך ההפניה ותנאי שיתוף הפעולה, ללא התחייבות.").body
                        elif row.get("verified_public_rfq"):
                            body = draft_project_interest(row["project_name"], row["city"],
                                clarification="נשמח לקבל מסמכי מכרז, תנאי סף, מפרט ומועד הגשה; זו בקשת מידע בלבד, לא הגשת הצעה.").body
                        else:
                            clarification = "נשמח לקבל מפרט פתחים, תכולה, לוח זמנים ותנאי התקשרות."
                            if row["revenue_axis"] == "residential_buildings":
                                clarification += " וכן מספר דירות ושלבי ביצוע."
                            body = draft_project_interest(row["project_name"], row["city"], clarification=clarification).body
                    assessment = "טיוטת בירור מותאמת בלבד; אין הגשת מכרז, התחייבות, הסכמה או פנייה." if body else "השהה טיוטה כשחסר שער מסחרי, זהות או הרשאה."
                elif role == "finance":
                    assessment = ("פרטי רכש והתקנה חסרים; אין בסיס להתחייבות" if any(peer_gaps.values()) else
                                  "ניתן לברר תנאים ומפרט בלבד; אסמכתאות עבר אינן רווח או תזרים צפוי.")
                else:
                    assessment = ("נדרשת השלמת מידע מספק/הנדסה לפני קידום" if any(peer_gaps.values()) else
                                  "כושר הביצוע הכללי מאפשר בירור, לא שריון קיבולת לפני מפרט ותזמון.")
                findings.append({"opportunity_id": ident, "source_sha256": row["source_sha256"],
                                 "open_questions": own_gaps, "peer_questions": peer_gaps,
                                 "responded_to": {p: first[p]["task_id"] for p in relevant},
                                 "assessment": assessment, "draft": body,
                                 "deferred_before_commitment": deferred, "commitment_authorized": False})
            result.update(status="action", summary="תגובה לממצאי המחלקות ובחירת צעד מוגבל לראיות.",
                          phase1_round=2, phase1_findings=findings)
            return result
        if role == "auditor":
            strategy = previous.get("phase1_strategy") or {}
            passed = (receipts_valid(first, phase1_roles(rows)) and receipts_valid(responses, ("sales", "finance", "operations"))
                      and receipts_valid({"strategy": strategy}, ("strategy",)))
            for row in rows:
                ident = row["opportunity_id"]
                verdict = finding(strategy, ident)
                sales = finding(responses.get("sales", {}), ident)
                if (row.get("ready_for_approval") is not False or row.get("phase1_decision") not in {"HOLD", "QUALIFIED"}
                    or verdict.get("outreach_authorized") is not False
                    or any(v.get("commitment_authorized") is not False or not v.get("responded_to") or
                           any(first.get(p, {}).get("task_id") != tid for p,tid in v.get("responded_to", {}).items())
                           for v in (finding(r, ident) for r in responses.values()))
                    or (verdict.get("decision") == "QUALIFIED" and
                        (not sales.get("draft") or verdict.get("approval_draft") != sales.get("draft")
                         or not row.get("contact_route", {}).get("permission_verified")
                         or any(verdict.get("department_questions", {}).values())))):
                    passed = False
            result.update(status="action" if passed else "missing_data", passed=passed,
                          summary="נבדקו ראיות, תגובות מומחים, מגבלות משפטיות וטיוטת בירור; אין אישור פנייה." if passed else "תיאום ההזדמנויות לא אומת.",
                          phase1_round=2)
            return result
        if role != "strategy":
            raise ValueError("invalid_phase1_second_round")
        findings = []
        for row in rows:
            ident = row["opportunity_id"]
            concerns = {r: finding(f, ident).get("open_questions", ["missing_role_finding"]) for r,f in first.items()}
            for r, f in responses.items():
                concerns[r] = list(dict.fromkeys(concerns.get(r, []) + finding(f, ident).get("open_questions", ["missing_response"])))
            commercial = row.get("commercial_evidence") or {}
            sales = finding(responses.get("sales", {}), ident)
            qualified = bool(commercial and all(not gaps for gaps in concerns.values()) and sales.get("draft"))
            if qualified:
                alternatives = ["בירור תנאי שיתוף ללא התחייבות" if row["revenue_axis"] == "referral_partners"
                                else "בקשת מסמכי מכרז ותנאי סף בלבד" if row.get("verified_public_rfq")
                                else "בירור מפרט, תכולה, לוח זמנים ותנאים",
                                "המתנה לקבלת מפרט/תנאים ממקור ישיר"]
                next_action = alternatives[0] + " — טיוטה לאישור בלבד."
                reason = "העדפת בירור מוגבל על פני השהיה: צורך ונתיב מאומתים, בסיס מקצועי/מסחרי ראשוני; לא אישור התקשרות."
            else:
                alternatives = ["בירור פנימי ממוקד של חסרי המקור", "המתנה לשינוי מאומת במקור"]
                next_action = commercial.get("next_action") or row["next_action"] if row.get("internal_review_ready") else "לאמת זהות, צורך והרשאה במקור."
                reason = "אי אפשר לקדם טיוטה לאישור לפני השלמת שערי הראיות החוסמים."
            findings.append({"opportunity_id": ident, "decision": "QUALIFIED" if qualified else "HOLD",
                             "alternatives": alternatives, "chosen_action": next_action, "reason": reason,
                             "department_questions": concerns, "approval_draft": sales.get("draft") if qualified else None,
                             "deferred_before_commitment": commercial.get("deferred_before_commitment", []),
                             "tender_eligibility_verified": commercial.get("tender_eligibility_verified"),
                             "ready_for_approval": False, "outreach_authorized": False})
        result.update(status="action", summary="הכרעה עסקית פנימית לאחר ממצאי המחלקות ותגובות, ללא אישור פנייה.",
                      phase1_round=2, phase1_findings=findings)
        return result
    findings = []
    for row in rows:
        axis = row["revenue_axis"]
        if role == "marketing":
            missing = ["canonical_identity_reconciliation"] if "requires" in row.get("dedup_status", "") or "required" in row.get("dedup_status", "") else []
            basis = row.get("dedup_status")
        elif role == "sales":
            missing = ([] if row.get("demand_status") == "active" else ["current_open_demand"])
            if not row.get("contact_route", {}).get("permission_verified"):
                missing.append("legal_contact_permission_and_recipient")
            if axis == "referral_partners":
                missing.append("willingness_and_referral_terms")
            basis = row.get("demand_status")
        elif role == "engineering":
            missing = ["project_scope_and_product_fit"] if axis != "referral_partners" else ["partner_project_scope"]
            basis = row.get("project_stage")
        elif role == "procurement":
            missing = ["project_specific_supplier_capacity_and_quote"]
            basis = context.get("capacity_state")
        elif role == "operations":
            missing = ["installation_capacity_and_timing"]
            basis = row.get("recorded_units")
        elif role == "finance":
            missing = ["commercial_value_and_full_cost", "payment_terms_and_cashflow"]
            basis = "no_project_specific_verified_economics"
        elif role == "strategy":
            missing = ["profitability_and_owner_time_tradeoff"]
            basis = row.get("first_building_fit")
        else:
            raise ValueError("invalid_phase1_role")
        commercial = row.get("commercial_evidence")
        # Canonical, source-specific assessment removes only the gates it
        # actually documents. Legal invitation, unique route and current
        # demand remain independently required in the sales/marketing checks.
        if commercial and commercial.get("kind") == "preliminary_source_screen":
            if role == "marketing" and row.get("contact_identity_status") == "verified_unique_business_route":
                missing = []
            elif role != "marketing":
                # Each department retains the constraints from its own source proof.
                missing = list(commercial["open_questions"].get(role, []))
            basis = {"pricing_snapshot_sha256": commercial.get("pricing_snapshot_sha256"),
                     "supplier_refs": [r["ref"] for r in commercial.get("supplier_evidence", [])],
                     "reference_only": True, "actual_profit": None}
        elif commercial:
            if role in {"engineering", "procurement", "operations", "finance", "strategy"}:
                missing = []
            elif role == "marketing" and row.get("contact_identity_status") == "verified_unique_business_route":
                missing = []
            elif role == "sales" and row.get("demand_status") == "active" and row.get("contact_route", {}).get("permission_verified"):
                missing = []
            basis = {"source_ref": commercial["ref"], "recorded_note": commercial["recorded_note"],
                     "scenario_margin_ils_ex_vat": commercial["scenario_margin_ils_ex_vat"]}
        findings.append({"opportunity_id": row["opportunity_id"], "source_sha256": row["source_sha256"],
                         "axis": axis, "basis": basis, "open_questions": missing})
    result.update(status="missing_data" if any(f["open_questions"] for f in findings) else "action",
                  summary="ממצאי שלב 1 לפי ראיות המקור; נתון חסר אינו אומדן.",
                  phase1_round=1, phase1_findings=findings)
    return result


def register_department_experts():
    from agents.base.agent_registry import agent_registry
    for role in ROLES:
        agent_registry.register(DepartmentExpert(role))




def audit_public_task_projection(context, research, tasks, previous_dates):
    """Independent deterministic check of post-research task projection.

    The existing native audit ran before network research. Validate the later
    projection before it can enter the daily plan or authorized writeback.
    Does not claim independent model QA.
    """
    import datetime as dt
    from engines.lead_acquisition_engine import public_opportunity_url
    candidates = {c["internal_task"]["id"]: c for c in research.get("candidates", [])
                  if c.get("internal_task") and (c.get("internal_review_ready") or c.get("draft_eligible"))}
    valid = (research.get("canonical_snapshot_sha256") == context.get("snapshot_sha256")
             and research.get("source_revision") == (context.get("governing_spec") or {}).get("revision")
             and research.get("verified_new_leads") == 0
             and all(research.get(k) is False for k in ("outreach_authorized", "crm_written", "sent_outreach"))
             and len(tasks) == len(candidates) == len({t.get("id") for t in tasks}))
    for task in tasks:
        try:
            candidate = candidates[task["id"]]
            original = candidate["internal_task"]
            due = min(original["internal_due"], previous_dates.get(task["id"], original["internal_due"]))
            checked = dt.datetime.fromisoformat(candidate["source_checked_at"])
            commercial = task.get("commercial_evidence")
            if commercial is not None and (commercial != candidate.get("commercial_evidence")
                    or commercial.get("snapshot_sha256") != context.get("snapshot_sha256")
                    or commercial.get("source_url") != candidate["source_url"]
                    or commercial.get("binding_quote") is not False
                    or commercial.get("verified_actual_profit") is not False
                    or commercial.get("estimated_profit_ils") is not None):
                valid = False
            if (checked.tzinfo is None or candidate.get("evidence_status") != "source_verified_candidate"
                    or task != {**original, "internal_due": due}
                    or public_opportunity_url(task["source_url"]) != candidate["source_url"]
                    or task["source_sha256"] != candidate["source_sha256"]
                    or task.get("execution") != "internal_review_only" or task.get("outreach_authorized") is not False
                    or task.get("decision") != "HOLD" or not task.get("missing_gates")
                    or not task.get("owner") or not task.get("next_action")):
                valid = False
        except (KeyError, TypeError, ValueError):
            valid = False
    return {"passed": bool(valid), "mode": "native_deterministic",
            "source_fingerprint": context.get("snapshot_sha256"),
            "task_ids": sorted(t["id"] for t in tasks) if valid else []}
