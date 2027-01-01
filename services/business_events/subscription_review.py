"""Subscription-only professional review bridge (existing event/task ledger).

Railway never calls an inference API here. Authenticated owner/orchestrator
attests separately observable subscription task artifacts; this is *not*
cryptographic platform/model-response verification or transport authorization.
"""
import copy
import datetime as dt
import hashlib
import json
import re
import uuid
from sqlalchemy.exc import IntegrityError

TYPE="business_event_subscription_review"
PENDING="awaiting_subscription_review"
MODE="subscription_agent_attested"
# Roles are derived per revenue axis from the existing Phase1 council.
# One initial artifact per relevant role and one bounded peer response from
# decision-bearing roles; no repeated debate for debate's sake.
ROLES=("marketing","sales","engineering","procurement","operations","finance","strategy","legal_tender","ceo","qa")



def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def _redact(value):
    if isinstance(value,dict):
        return {k:_redact(v) for k,v in value.items() if not re.search(r"(?i)(credential|token|api_key|password|secret|private_key)",k)}
    if isinstance(value,list):
        return [_redact(v) for v in value]
    if isinstance(value,str):
        # Public source URLs and opaque canonical hashes remain intact. Strip
        # actual contact/email/secret-shaped text, never send CRM raw rows.
        value=re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}","[redacted email]",value)
        value=re.sub(r"(?<![\w])(?:\+?972|0)[-\s]?\d(?:[-\s]?\d){7,9}(?![\w])","[redacted phone]",value)
        value=re.sub(r"(?i)\b(?:sk|bearer)[-\s][A-Za-z0-9_.-]{16,}\b","[redacted secret]",value)
        return re.sub(r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:api[_ -]?key|password|secret|access[_ -]?token)\s*[:=]\s*[^\s,;]+|(?:ת\.ז\.|מספר זהות)\s*[:=]?\s*\d{8,9})","[redacted sensitive]",value)
    return value


def role_plan(packet):
    """Per-candidate professional scope; actual source material controls tender/partner needs."""
    plan={}
    for row in packet["candidates"]:
        commercial=row.get("commercial_evidence") or {}
        axis=row.get("revenue_axis")
        if axis in {"private_homes","residential_buildings"}:
            initial=["marketing","sales","engineering","procurement","operations","finance","strategy"]
            peer=["sales","finance","operations"]
        elif axis=="referral_partners":
            initial=["marketing","sales","finance","strategy"]
            peer=["sales","strategy"]
            questions=commercial.get("open_questions") or {}
            for role in ("procurement","operations","engineering"):
                if questions.get(role) or (role in {"procurement","operations"} and commercial.get("supplier_evidence")):
                    initial.append(role)
        else:
            raise ValueError("subscription_revenue_axis_invalid")
        if row.get("verified_public_rfq") or commercial.get("tender_eligibility_verified") is not None:
            initial.append("legal_tender")
        plan[row["opportunity_id"]]={"initial":list(dict.fromkeys(initial)),"peer":list(dict.fromkeys(peer))}
    return plan


def _current_source_day(packet):
    from zoneinfo import ZoneInfo
    now=dt.datetime.now(ZoneInfo("Asia/Jerusalem"))
    try:
        return bool(packet.get("candidates")) and all(
            (stamp:=dt.datetime.fromisoformat(row["source_checked_at"].replace("Z","+00:00"))).tzinfo is not None
            and stamp.astimezone(now.tzinfo).date()==now.date() and stamp<=now
            for row in packet["candidates"])
    except (KeyError,ValueError,AttributeError,TypeError):
        return False


def _response_text(value, minimum, maximum):
    return isinstance(value,str) and minimum<=len(value.strip())<=maximum and _redact(value)==value


def persist_pending(event_id,research,context,trace_id=None):
    from services.business_events.owner_decisions import phase1_approval_packet
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.business_events.runtime import tenant
    packet=phase1_approval_packet(research,context)
    if not packet:
        return {"status":"not_applicable","reason":"no_bounded_subscription_review_packet","specialists":{}}
    if not _current_source_day(packet["packet"]):
        return {"status":"blocked","reason":"subscription_source_checked_day_stale","specialists":{}}
    redacted=_redact(packet["packet"])
    plan=role_plan(packet["packet"])
    tid=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:subscription-review:"+tenant()+":"+event_id+":"+packet["sha256"]))
    challenge=digest({"task_id":tid,"packet_sha256":packet["sha256"],"redacted_sha256":digest(redacted),"role_plan_sha256":digest(plan)})
    data={"business_id":tenant(),"event_id":event_id,"phase1_packet_sha256":packet["sha256"],
          "redacted_packet_sha256":digest(redacted),"packet":redacted,"challenge":challenge,
          "role_plan":plan,"role_plan_sha256":digest(plan),
          "phase1_material_digests":{r["opportunity_id"]:r["phase1_qa_material_sha256"] for r in packet["packet"]["candidates"]}}
    try:
        with get_session() as s:
            task=s.get(TaskModel,tid)
            if task is None:
                s.add(TaskModel(id=tid,type=TYPE,action="review_exact_source_packet",status=PENDING,
                    trace_id=trace_id,input_data=data,risk_level=1,cost_usd=0))
            elif task.type!=TYPE or task.input_data!=data:
                raise ValueError("subscription_review_task_identity_conflict")
    except IntegrityError:
        pass
    with get_session() as s:
        task=s.get(TaskModel,tid)
        if not task or task.type!=TYPE or task.input_data!=data:
            raise ValueError("subscription_review_task_readback_unverified")
    return {"status":PENDING,"task_id":tid,"packet_sha256":packet["sha256"],
            "redacted_packet_sha256":data["redacted_packet_sha256"],"specialists":{},
            "reason":"subscription_specialists_and_independent_qa_required",
            "external_execution":False,"railway_inference_calls":0}


def _task_dict(task):
    return {k:getattr(task,k) for k in ("id","type","status","input_data","output_data")}


def claim_artifact_identities(session,task,receipt):
    """Bind attested task references and exact text globally per tenant.

    Deterministic existing TaskModel primary keys are atomic across workers,
    kinds and packets. Claims are done bookkeeping, not a parallel work queue.
    Also check historical completed receipts predating claims.
    """
    from services.storage.models.task import TaskModel
    from services.business_events.runtime import tenant
    refs={a["task_ref"] for a in receipt["artifacts"]}
    hashes={a["sha256"] for a in receipt["artifacts"]}
    for prior in session.query(TaskModel).filter_by(type=TYPE,status="done").yield_per(50):
        if prior.id==task.id or (prior.input_data or {}).get("business_id")!=tenant():
            continue
        old=(prior.output_data or {}).get("receipt") or {}
        for artifact in old.get("artifacts",[]):
            if isinstance(artifact,dict) and (artifact.get("task_ref") in refs or artifact.get("sha256") in hashes):
                raise ValueError("subscription_artifact_reused_across_packets")
    keys=[("reference",value) for value in sorted(refs)]+[("text",value) for value in sorted(hashes)]
    for kind,value in keys:
        ident=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:subscription-artifact:"+tenant()+":"+kind+":"+digest(value)))
        if session.get(TaskModel,ident) is not None:
            raise ValueError("subscription_artifact_reused_across_packets")
        session.add(TaskModel(id=ident,type="subscription_artifact_identity",action="bind_attested_artifact",
            status="done",cost_usd=0,input_data={"business_id":tenant(),"review_task_id":task.id,"identity_kind":kind}))
    try:
        session.flush()
    except IntegrityError as exc:
        # Race between different pending packets claiming the same artifact;
        # the containing transaction rolls back every partial claim and review.
        raise ValueError("subscription_artifact_reused_across_packets") from exc


def _phase1_pending_current(task,event,context,policy):
    from services.business_events.runtime import tenant
    from services.business_events.owner_decisions import phase1_approval_packet,opportunity_decision
    inputs=task.input_data or {};output=(event.output or {}) if event else {}
    research=output.get("public_opportunity_research") or {}
    if (not event or event.business_id!=tenant() or event.status not in {"analyzed","review_required"}
            or not (output.get("independent_auditor") or {}).get("passed")
            or not (research.get("projection_audit") or {}).get("passed")
            or (output.get("ai_specialists") or {}).get("task_id")!=task.id
            or inputs.get("packet",{}).get("source_fingerprint")!=context.get("snapshot_sha256")
            or inputs.get("packet",{}).get("spec_revision")!=policy.get("revision")
            or not _current_source_day(inputs.get("packet",{}))):
        return False
    try:
        packet=phase1_approval_packet(research,{**context,"governing_spec":policy})
        if (not packet or packet["sha256"]!=inputs.get("phase1_packet_sha256")
                or digest(_redact(packet["packet"]))!=inputs.get("redacted_packet_sha256")
                or role_plan(packet["packet"])!=inputs.get("role_plan")):
            return False
        for row in research.get("candidates",[]):
            if row.get("opportunity_id") not in inputs.get("phase1_material_digests",{}):continue
            state=opportunity_decision(row["opportunity_id"])
            if state=="REJECT" or (state=="REOPENED" and row.get("owner_decision")!="REOPENED"):return False
        return True
    except (KeyError,TypeError,ValueError):return False


def pending_packets():
    """Read-only authenticated transport of exact bounded pending packets."""
    from services.business_events.runtime import tenant
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.storage.models.business_event import BusinessEventModel
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    context=load_business_context();policy=load_governing_spec()
    if context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version" or policy.get("health")!="read_ok":
        return {"status":"blocked","reason":"subscription_current_source_unverified","packets":[]}
    packets=[];stale=eligible=0
    with get_session() as s:
        # Filter before applying the bound, so old or other-tenant records
        # cannot crowd out active work. FIFO prevents newest-first starvation.
        rows=s.query(TaskModel).filter_by(type=TYPE,status=PENDING).order_by(
            TaskModel.created_at.asc(),TaskModel.id.asc()).yield_per(50)
        for task in rows:
            inputs=task.input_data or {}
            if inputs.get("business_id")!=tenant():continue
            event=s.get(BusinessEventModel,inputs.get("event_id"))
            from services.business_events.general_subscription_review import SCOPE,current_general
            if inputs.get("scope_kind")==SCOPE:
                current=current_general(task,event,context,policy)
            else:
                current=_phase1_pending_current(task,event,context,policy)
            if not current:
                stale+=1;continue
            eligible+=1
            if len(packets)<50:
                packets.append({"task_id":task.id,**copy.deepcopy(inputs),"status":PENDING})
    return {"status":"review_packets","packets":packets,"stale_or_unverified_count":stale,
            "eligible_count":eligible,"eligible_not_returned_count":max(0,eligible-len(packets)),
            "external_execution":False,"railway_inference_calls":0}


def _validate_receipt(receipt,inputs):
    if not isinstance(receipt,dict) or set(receipt)!={"packet_sha256","redacted_packet_sha256","role_plan_sha256","challenge","artifacts","candidate_verdicts"}:
        raise ValueError("subscription_receipt_schema_invalid")
    for key,expected in (("packet_sha256",inputs["phase1_packet_sha256"]),
                         ("redacted_packet_sha256",inputs["redacted_packet_sha256"]),
                         ("role_plan_sha256",inputs["role_plan_sha256"]),("challenge",inputs["challenge"])):
        if receipt[key]!=expected:
            raise ValueError("subscription_receipt_packet_mismatch")
    ids=inputs["phase1_material_digests"]
    plan=inputs["role_plan"]
    if (set(plan)!=set(ids) or digest(plan)!=inputs["role_plan_sha256"]
            or role_plan(inputs["packet"])!=plan):
        raise ValueError("subscription_role_plan_unverified")
    scopes={}
    for ident,roles in plan.items():
        for phase in ("initial","peer"):
            for role in roles[phase]:
                scopes.setdefault((phase,role),set()).add(ident)
    scopes[("ceo","ceo")]=set(ids)
    scopes[("qa","qa")]=set(ids)
    artifacts=receipt["artifacts"]
    if not isinstance(artifacts,list) or len(artifacts)!=len(scopes):
        raise ValueError("subscription_independent_roles_missing")
    refs=set();hashes=set();seen={};last_phase=-1
    order={"initial":0,"peer":1,"ceo":2,"qa":3}
    decisions={}
    for artifact in artifacts:
        fields={"phase","role","task_ref","text","sha256","packet_sha256","candidate_ids",
                "responds_to","peer_findings","candidate_determinations"}
        if not isinstance(artifact,dict) or set(artifact)!=fields:
            raise ValueError("subscription_artifact_schema_invalid")
        phase,role,ref,text=artifact["phase"],artifact["role"],artifact["task_ref"],artifact["text"]
        k=(phase,role);scope=scopes.get(k)
        if (scope is None or k in seen or order[phase]<last_phase
                or not isinstance(ref,str) or not re.fullmatch(r"[A-Za-z0-9_:/.-]{8,200}",ref)
                or "://" in ref or _redact(ref)!=ref or ref in refs or not _response_text(text,20,8000)
                or artifact["sha256"]!=hashlib.sha256(text.encode()).hexdigest() or artifact["sha256"] in hashes
                or artifact["packet_sha256"]!=inputs["phase1_packet_sha256"]
                or not isinstance(artifact["candidate_ids"],list) or sorted(artifact["candidate_ids"])!=sorted(scope)):
            raise ValueError("subscription_artifact_identity_or_scope_invalid")
        # Each peer reads the relevant other initial specialists' artifacts;
        # CEO receives all initial+peer results; QA receives everything incl CEO.
        expected_refs=set()
        if phase=="peer":
            expected_refs={v["task_ref"] for (p,r),v in seen.items() if p=="initial" and r!=role
                           and set(v["candidate_ids"]) & scope}
            if not expected_refs:
                raise ValueError("subscription_peer_evidence_missing")
        elif phase in {"ceo","qa"}:
            expected_refs={v["task_ref"] for v in seen.values()}
        received=artifact["responds_to"]
        if not isinstance(received,list) or sorted(received)!=sorted(expected_refs):
            raise ValueError("subscription_peer_or_synthesis_dependency_mismatch")
        findings=artifact["peer_findings"]
        if phase=="peer":
            if not isinstance(findings,dict) or set(findings)!=scope:
                raise ValueError("subscription_peer_candidate_coverage_missing")
            for finding in findings.values():
                if (not isinstance(finding,dict) or set(finding)!={"outcome","reason"}
                        or finding["outcome"] not in {"adjusted","no_material_improvement"}
                        or not _response_text(finding["reason"],10,1000)):
                    raise ValueError("subscription_peer_response_unverified")
        elif findings!={}:
            raise ValueError("subscription_unexpected_peer_findings")
        det=artifact["candidate_determinations"]
        if phase in {"ceo","qa"}:
            if not isinstance(det,dict) or set(det)!=scope:
                raise ValueError("subscription_determination_coverage_missing")
            for ident,d in det.items():
                if (not isinstance(d,dict) or set(d)!={"material_sha256","passed","reason"}
                        or d["material_sha256"]!=ids[ident] or type(d["passed"]) is not bool
                        or not _response_text(d["reason"],10,1500)):
                    raise ValueError("subscription_determination_invalid")
            decisions[phase]=det
        elif det!={}:
            raise ValueError("subscription_unexpected_determination")
        refs.add(ref);hashes.add(artifact["sha256"]);seen[k]=artifact;last_phase=order[phase]
    if set(seen)!=set(scopes):
        raise ValueError("subscription_independent_roles_missing")
    verdicts=receipt["candidate_verdicts"]
    if not isinstance(verdicts,dict) or set(verdicts)!=set(ids):
        raise ValueError("subscription_verdict_coverage_missing")
    result={}
    for ident,material in ids.items():
        v=verdicts[ident]
        if (not isinstance(v,dict) or set(v)!={"material_sha256","qa_passed","ceo_passed","reason"}
                or v["material_sha256"]!=material or type(v["qa_passed"]) is not bool or type(v["ceo_passed"]) is not bool
                or v["qa_passed"] is not decisions["qa"][ident]["passed"]
                or v["ceo_passed"] is not decisions["ceo"][ident]["passed"]
                or not _response_text(v["reason"],10,1500)):
            raise ValueError("subscription_candidate_verdict_invalid")
        result[ident]={"material_sha256":material,"passed":v["qa_passed"] and v["ceo_passed"],"reason":v["reason"]}
    return result


def verified_subscription_task(task,ident,material,packet,event_id,passed):
    """Shared strict readback validator; no provider response ID is invented."""
    t=task if isinstance(task,dict) else _task_dict(task) if task else {}
    inputs=t.get("input_data") or {};out=t.get("output_data") or {}
    try:
        if (t.get("type")!=TYPE or t.get("status")!="done" or inputs.get("event_id")!=event_id
                or inputs.get("phase1_packet_sha256")!=packet or inputs.get("phase1_material_digests",{}).get(ident)!=material
                or out.get("status")!=MODE or out.get("attested_by") not in {"authenticated_owner","authorized_subscription_orchestrator"}
                or out.get("platform_model_execution_independently_verified") is not False
                or out.get("external_execution") is not False or out.get("railway_inference_calls")!=0
                or out.get("phase1_packet_sha256")!=packet or out.get("task_id")!=t.get("id")
                or digest(inputs["packet"])!=inputs["redacted_packet_sha256"]
                or digest(out["receipt"])!=out.get("receipt_sha256")):
            return False
        verdicts=_validate_receipt(out["receipt"],inputs)
        return out.get("phase1_candidate_verdicts")==verdicts and verdicts[ident]["passed"] is passed
    except (KeyError,TypeError,ValueError):
        return False


def submit_review(task_id,receipt,*,attested_by,confirmed):
    """Owner-authorized exact attestation; CAS both existing task and event.

    Server verifies authorization, artifact identity/digest, scope and current
    gates. It cannot independently attest ChatGPT platform task execution.
    """
    from services.business_events.runtime import tenant
    from services.business_events.owner_decisions import phase1_approval_packet, phase1_material_digest, opportunity_decision
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.storage.models.business_event import BusinessEventModel
    from sqlalchemy import update
    if confirmed is not True or attested_by not in {"authenticated_owner","authorized_subscription_orchestrator"}:
        raise ValueError("subscription_attestation_authority_required")
    context=load_business_context(); policy=load_governing_spec()
    context={**context,"governing_spec":policy}
    if context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version" or policy.get("health")!="read_ok":
        raise ValueError("subscription_current_source_unverified")
    with get_session() as s:
        task=s.query(TaskModel).filter_by(id=task_id,type=TYPE).with_for_update().one_or_none()
        if not task or (task.input_data or {}).get("business_id")!=tenant():
            raise ValueError("subscription_review_task_missing")
        inputs=task.input_data
        from services.business_events.general_subscription_review import SCOPE,submit_general
        if inputs.get("scope_kind")==SCOPE:
            return submit_general(s,task,receipt,context,policy,attested_by)
        verdicts=_validate_receipt(receipt,inputs)
        receipt_hash=digest(receipt)
        if task.status=="done":
            if (task.output_data or {}).get("receipt_sha256")!=receipt_hash:
                raise ValueError("subscription_receipt_conflict")
            event=s.get(BusinessEventModel,inputs.get("event_id"))
            output=(event.output or {}) if event else {}
            research=output.get("public_opportunity_research") or {}
            if (not event or event.business_id!=tenant() or event.status not in {"analyzed","review_required"}
                    or not (output.get("independent_auditor") or {}).get("passed")
                    or not (research.get("projection_audit") or {}).get("passed")
                    or (output.get("ai_specialists") or {}).get("subscription_receipt_sha256")!=receipt_hash
                    or inputs["packet"].get("source_fingerprint")!=context.get("snapshot_sha256")
                    or inputs["packet"].get("spec_revision")!=policy.get("revision")
                    or not _current_source_day(inputs["packet"])):
                raise ValueError("subscription_replay_source_or_policy_stale")
            for ident in verdicts:
                if opportunity_decision(ident) in {"REJECT","REOPENED"}:
                    raise ValueError("subscription_replay_owner_decision_changed")
            return {"status":MODE,"task_id":task.id,"replayed":True,"external_execution":False}
        if task.status!=PENDING:
            raise ValueError("subscription_review_not_pending")
        event=s.query(BusinessEventModel).filter_by(id=inputs["event_id"],business_id=tenant()).with_for_update().one_or_none()
        output=copy.deepcopy(event.output or {}) if event else {}
        research=output.get("public_opportunity_research") or {}
        if (not event or event.status not in {"analyzed","review_required"}
                or not output.get("independent_auditor",{}).get("passed") or not (research.get("projection_audit") or {}).get("passed")
                or (output.get("ai_specialists") or {}).get("task_id")!=task.id
                or output.get("source_fingerprint")!=context.get("snapshot_sha256")
                or research.get("canonical_snapshot_sha256")!=context.get("snapshot_sha256")
                or research.get("source_revision")!=policy.get("revision")):
            raise ValueError("subscription_event_source_or_policy_stale")
        packet=phase1_approval_packet(research,context)
        if (not packet or packet["sha256"]!=inputs["phase1_packet_sha256"]
                or digest(_redact(packet["packet"]))!=inputs["redacted_packet_sha256"]
                or role_plan(packet["packet"])!=inputs.get("role_plan")
                or not _current_source_day(packet["packet"])):
            raise ValueError("subscription_exact_material_changed")
        selected={r["opportunity_id"]:r for r in research["candidates"] if r.get("phase1_decision")=="QUALIFIED"
                  and r.get("opportunity_id") in verdicts}
        if set(selected)!=set(verdicts):
            raise ValueError("subscription_current_candidates_missing")
        for ident,row in selected.items():
            state=opportunity_decision(ident)
            if state=="REJECT" or (state=="REOPENED" and row.get("owner_decision")!="REOPENED"):
                raise ValueError("subscription_owner_decision_changed")
            if phase1_material_digest(row,policy["revision"])!=verdicts[ident]["material_sha256"]:
                raise ValueError("subscription_exact_material_changed")
        claim_artifact_identities(s,task,receipt)
        out={"status":MODE,"task_id":task.id,"attested_by":attested_by,"receipt":receipt,
             "receipt_sha256":receipt_hash,"phase1_packet_sha256":inputs["phase1_packet_sha256"],
             "phase1_candidate_verdicts":verdicts,"platform_model_execution_independently_verified":False,
             "railway_inference_calls":0,"external_execution":False}
        cas=s.execute(update(TaskModel).where(TaskModel.id==task.id,TaskModel.status==PENDING)
            .values(status="done",output_data=out,completed_at=dt.datetime.now(dt.timezone.utc).isoformat(),cost_usd=0))
        if cas.rowcount!=1:
            raise ValueError("subscription_review_claim_lost")
        ready=[]
        for ident,row in selected.items():
            v=verdicts[ident]
            row.update(phase1_qa_task_id=task.id,phase1_qa_source_event_id=event.id,
                phase1_qa_packet_sha256=inputs["phase1_packet_sha256"],phase1_qa_material_sha256=v["material_sha256"],
                phase1_qa_reason=v["reason"],phase1_qa_outcome="approved" if v["passed"] else "rejected",
                phase1_qa_reused=False,phase1_qa_mode=MODE,outreach_authorized=False)
            if v["passed"]:
                row.update(phase1_decision="READY_FOR_APPROVAL",ready_for_approval=True,
                           approval_required=True,phase1_missing_gates=[])
                ready.append(ident)
            else:
                row.update(phase1_decision="HOLD",ready_for_approval=False,
                           phase1_missing_gates=["professional_qa_rejected_requires_material_change"])
        output["ai_specialists"]={**output["ai_specialists"],"status":MODE,"subscription_receipt_sha256":receipt_hash,
            "qa":{"status":MODE,"task_id":task.id},"external_execution":False}
        decision=output.get("ceo_decision") or {}
        decision["phase1_ready_for_approval"]=list(dict.fromkeys([*decision.get("phase1_ready_for_approval",[]),*ready]))
        output["ceo_decision"]=decision
        event.output=output
    return {"status":MODE,"task_id":task_id,"ready_for_approval":ready,"replayed":False,
            "external_execution":False,"railway_inference_calls":0,
            "platform_model_execution_independently_verified":False}
