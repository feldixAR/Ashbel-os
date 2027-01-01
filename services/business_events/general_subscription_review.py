"""General CEO review via existing subscription task ledger; no inference or execution."""
import copy
import datetime as dt
import hashlib
import re
import uuid
from zoneinfo import ZoneInfo
from sqlalchemy.exc import IntegrityError

from services.business_events.subscription_review import TYPE,PENDING,MODE,digest,_redact,_response_text

SCOPE="general_ceo_review"
NATIVE_ROLES=("sales","engineering","procurement","pricing","operations","finance","marketing","strategy","pmo","knowledge")
SCOPES={"portfolio","deal","deal_priorities"}

def material(event,context,departments,decision):
    """Bounded evidence, not a raw CRM dump or a fabricated opportunity."""
    policy=context.get("governing_spec") or {}
    facts=event.get("facts") or {}
    day=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    if (event.get("event_type")!="source.snapshot" or facts.get("review_scope","portfolio") not in SCOPES
            or not (event.get("source_ref")=="ashbelos:owner-console" or event.get("source")=="scheduled_management")
            or context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version"
            or policy.get("health")!="read_ok" or not policy.get("revision")
            or facts.get("snapshot_sha256")!=context.get("snapshot_sha256")
            or facts.get("spec_revision")!=policy["revision"]
            or not context.get("source_version") or context.get("as_of_date_il")!=day):
        return None
    initial=[r for r in NATIVE_ROLES if r in departments]
    if len(initial)<2:
        return None
    # Scope only the already audited priorities; no private names or raw CRM rows.
    refs=set(facts.get("owner_review_refs") or [])
    for row in decision.get("priority_items") or []:
        if isinstance(row,dict):
            refs.add((row.get("evidence") or {}).get("range"))
    rows=[]
    for item in context.get("actions") or []:
        evidence=item.get("evidence") or {}
        ref=evidence.get("range")
        if (ref not in refs or not isinstance(ref,str) or not re.fullmatch(r"'(?:תור עבודה|לידים)'!A\d+:[A-Z]+\d+",ref)
                or evidence.get("snapshot_sha256")!=context["snapshot_sha256"]):
            continue
        rows.append({"reference":ref,"kind":_redact(str(item.get("kind","")))[:60],
                     "action":_redact(str(item.get("action","")))[:400],
                     "disposition":_redact(str(item.get("disposition","")))[:60],
                     "due_date":item.get("due_date") if isinstance(item.get("due_date"),str) and
                         re.fullmatch(r"\d{4}-\d{2}-\d{2}",item["due_date"]) else None})
        if len(rows)>=12: break
    review=context.get("lead_review") or {}
    counts={key:review[key] for key in ("identified_records","active_unclosed_records","missing_next_action",
                    "missing_followup_date","dated_due_today","dated_overdue")
            if type(review.get(key)) is int and review[key]>=0}
    # Owner query is the explicitly requested review subject, capped/redacted.
    packet={"scope_kind":SCOPE,"source_fingerprint":context["snapshot_sha256"],
            "spec_revision":policy["revision"],"source_version":context["source_version"],"source_day":day,
            "review_scope":facts.get("review_scope","portfolio"),
            "owner_question":_redact(str(facts.get("owner_question") or ""))[:800],
            "counts":counts,"records":rows,
            "native_role_statuses":{r:_redact(str(departments[r].get("status","unverified")))[:70] for r in initial},
            "native_decision_code":_redact(str(decision.get("code","")))[:100],
            "capacity_state":context.get("capacity_state") if context.get("capacity_state") in {"confirmed","unknown","blocked"} else "unknown",
            "marketing_paused":context.get("marketing_paused") is not False,
            "external_execution_authorized":False}
    # At least one actual question, scoped record or verified aggregate; no
    # autonomous model review for an empty source/ordinary chat greeting.
    if not (packet["owner_question"] or rows or counts):
        return None
    peer=[r for r in ("sales","finance","operations","strategy","pmo") if r in initial][:3]
    if not peer: peer=initial[:1]
    return {"packet":packet,"plan":{"initial":initial,"peer":peer},"sha256":digest(packet)}

def persist_general(event,context,departments,decision,trace_id):
    from services.business_events.runtime import tenant
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    data=material(event,context,departments,decision)
    if not data:return None
    packet,plan,sha=data["packet"],data["plan"],data["sha256"]
    tid=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:general-subscription:"+tenant()+":"+event["id"]+":"+sha))
    inputs={"scope_kind":SCOPE,"business_id":tenant(),"event_id":event["id"],"packet":packet,
            "packet_sha256":sha,"role_plan":plan,"role_plan_sha256":digest(plan),
            "challenge":digest({"task_id":tid,"packet_sha256":sha,"role_plan_sha256":digest(plan)})}
    try:
        with get_session() as s:
            task=s.get(TaskModel,tid)
            if task is None:s.add(TaskModel(id=tid,type=TYPE,action=SCOPE,status=PENDING,input_data=inputs,trace_id=trace_id,cost_usd=0))
            elif task.type!=TYPE or task.input_data!=inputs:raise ValueError("general_subscription_identity_conflict")
    except IntegrityError:pass
    with get_session() as s:
        task=s.get(TaskModel,tid)
        if not task or task.input_data!=inputs or task.type!=TYPE:raise ValueError("general_subscription_readback_unverified")
    return {"status":PENDING,"scope_kind":SCOPE,"task_id":tid,"packet_sha256":sha,
            "specialists":{},"reason":"general_subscription_specialists_peer_ceo_qa_required",
            "railway_inference_calls":0,"external_execution":False}

def current_general(task,event,context,policy):
    from services.business_events.runtime import tenant
    output=(event.output or {}) if event else {}
    inputs=task.input_data or {}
    if (not event or event.business_id!=tenant() or event.status not in {"analyzed","review_required"}
            or not (output.get("independent_auditor") or {}).get("passed")
            or (output.get("ai_specialists") or {}).get("task_id")!=task.id
            or output.get("source_fingerprint")!=context.get("snapshot_sha256")):return False
    # Existing row fields only; no new event or side effect.
    ev={k:getattr(event,k) for k in ("id","source","source_ref","event_type","facts")}
    data=material(ev,{**context,"governing_spec":policy},output.get("departments") or {},output.get("ceo_decision") or {})
    return bool(data and data["sha256"]==inputs.get("packet_sha256") and data["packet"]==inputs.get("packet")
                  and data["plan"]==inputs.get("role_plan") and digest(data["plan"])==inputs.get("role_plan_sha256"))

def validate_general(receipt,inputs):
    if not isinstance(receipt,dict) or set(receipt)!={"packet_sha256","role_plan_sha256","challenge","artifacts"}:
        raise ValueError("general_subscription_receipt_schema")
    for k in ("packet_sha256","role_plan_sha256","challenge"):
        if receipt[k]!=inputs[k]:raise ValueError("general_subscription_packet_mismatch")
    if digest(inputs["packet"])!=inputs["packet_sha256"] or digest(inputs["role_plan"])!=inputs["role_plan_sha256"]:
        raise ValueError("general_subscription_material_mismatch")
    plan=inputs["role_plan"]
    scope={(phase,role) for phase in ("initial","peer") for role in plan[phase]}|{("ceo","ceo"),("qa","qa")}
    artifacts=receipt["artifacts"]
    if not isinstance(artifacts,list) or len(artifacts)!=len(scope):raise ValueError("general_subscription_role_coverage")
    seen={};refs=set();hashes=set();order={"initial":0,"peer":1,"ceo":2,"qa":3};last=-1
    for artifact in artifacts:
        if not isinstance(artifact,dict) or set(artifact)!={"phase","role","task_ref","text","sha256","packet_sha256","responds_to","passed","reason"}:
            raise ValueError("general_subscription_artifact_schema")
        phase,role,ref,text=(artifact[k] for k in ("phase","role","task_ref","text"))
        key=(phase,role)
        if (key not in scope or key in seen or order[phase]<last or not isinstance(ref,str)
                or not re.fullmatch(r"[A-Za-z0-9_:/.-]{8,200}",ref) or "://" in ref or _redact(ref)!=ref or ref in refs
                or not _response_text(text,20,8000) or artifact["sha256"]!=hashlib.sha256(text.encode()).hexdigest()
                or artifact["sha256"] in hashes or artifact["packet_sha256"]!=inputs["packet_sha256"]
                or not _response_text(artifact["reason"],10,1500)
                or (type(artifact["passed"]) is not bool if phase in {"ceo","qa"} else artifact["passed"] is not None)):
            raise ValueError("general_subscription_artifact_identity")
        required=({a["task_ref"] for (p,r),a in seen.items() if p=="initial" and r!=role} if phase=="peer" else
                  {a["task_ref"] for a in seen.values()} if phase in {"ceo","qa"} else set())
        if not isinstance(artifact["responds_to"],list) or sorted(artifact["responds_to"])!=sorted(required):
            raise ValueError("general_subscription_peer_dependency")
        seen[key]=artifact;refs.add(ref);hashes.add(artifact["sha256"]);last=order[phase]
    if set(seen)!=scope:raise ValueError("general_subscription_role_coverage")
    ceo=seen[("ceo","ceo")];qa=seen[("qa","qa")]
    return {"passed":ceo["passed"] and qa["passed"],"ceo_advice":ceo["text"] if ceo["passed"] and qa["passed"] else None,
            "qa_reason":qa["reason"],"ceo_reason":ceo["reason"],"roles":plan}

def submit_general(session,task,receipt,context,policy,attested_by):
    from services.business_events.runtime import tenant
    from services.storage.models.business_event import BusinessEventModel
    from services.storage.models.task import TaskModel
    from sqlalchemy import update
    inputs=task.input_data
    result=validate_general(receipt,inputs);sha=digest(receipt)
    if task.status=="done":
        if (task.output_data or {}).get("receipt_sha256")!=sha:raise ValueError("subscription_receipt_conflict")
        event=session.get(BusinessEventModel,inputs.get("event_id"))
        if (not current_general(task,event,context,policy)
                or (event.output.get("ai_specialists") or {}).get("subscription_receipt_sha256")!=sha):
            raise ValueError("subscription_replay_source_or_policy_stale")
        return {"status":MODE,"task_id":task.id,"replayed":True,"external_execution":False}
    if task.status!=PENDING:raise ValueError("subscription_review_not_pending")
    event=session.query(BusinessEventModel).filter_by(id=inputs["event_id"],business_id=tenant()).with_for_update().one_or_none()
    if not current_general(task,event,context,policy):raise ValueError("general_subscription_source_stale")
    from services.business_events.subscription_review import claim_artifact_identities
    claim_artifact_identities(session,task,receipt)
    out={"status":MODE,"scope_kind":SCOPE,"task_id":task.id,"attested_by":attested_by,"receipt":receipt,
         "receipt_sha256":sha,"platform_model_execution_independently_verified":False,"railway_inference_calls":0,
         "external_execution":False,"review":result}
    cas=session.execute(update(TaskModel).where(TaskModel.id==task.id,TaskModel.status==PENDING)
        .values(status="done",output_data=out,completed_at=dt.datetime.now(dt.timezone.utc).isoformat(),cost_usd=0))
    if cas.rowcount!=1:raise ValueError("subscription_review_claim_lost")
    output=copy.deepcopy(event.output)
    output["ai_specialists"]={**output["ai_specialists"],"status":MODE,"subscription_receipt_sha256":sha,
        "general_review":result,"external_execution":False,"railway_inference_calls":0}
    output["ceo_decision"]["department_deliberation"]={"status":MODE,"source_fingerprint":context["snapshot_sha256"],
        "verified_internal_advice":result,"new_ceo_model_decision":False,"external_execution":False}
    event.output=output
    return {"status":MODE,"task_id":task.id,"scope_kind":SCOPE,"review":result,"replayed":False,"external_execution":False,
            "railway_inference_calls":0,"platform_model_execution_independently_verified":False}


def owner_overview_reviews(context,policy):
    """Current general review receipts only, independently revalidated at readback."""
    from services.business_events.runtime import tenant
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.storage.models.business_event import BusinessEventModel
    if context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version" or policy.get("health")!="read_ok":
        return []
    rows=[]
    with get_session() as s:
        tasks=s.query(TaskModel).filter_by(type=TYPE,action=SCOPE).order_by(TaskModel.created_at.desc()).limit(20).all()
        for task in tasks:
            inputs=task.input_data or {};out=task.output_data or {}
            if inputs.get("business_id")!=tenant() or task.status not in {PENDING,"done"}:continue
            event=s.get(BusinessEventModel,inputs.get("event_id"))
            if not current_general(task,event,context,policy):continue
            item={"task_id":task.id,"status":PENDING,"scope":inputs["packet"]["review_scope"],
                  "question":inputs["packet"]["owner_question"],"roles":inputs["role_plan"],"external_execution":False}
            if task.status=="done":
                try:
                    verified=validate_general(out["receipt"],inputs)
                    if (out.get("receipt_sha256")!=digest(out["receipt"]) or out.get("review")!=verified
                            or out.get("attested_by") not in {"authenticated_owner","authorized_subscription_orchestrator"}
                            or (event.output.get("ai_specialists") or {}).get("subscription_receipt_sha256")!=out["receipt_sha256"]):
                        continue
                    item.update(status=MODE,review=verified,platform_model_execution_independently_verified=False)
                except (KeyError,ValueError,TypeError):continue
            rows.append(item)
    return rows
