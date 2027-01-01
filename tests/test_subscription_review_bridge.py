import copy
import hashlib
import uuid
from unittest.mock import Mock

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes import owner_web,mcp
from services.business_events import subscription_review as bridge,owner_decisions
from services.business_events import phase2_handoff
from services.storage import db
from services.storage.models.task import TaskModel
from services.storage.models.business_event import BusinessEventModel
from tests.test_phase2_handoff import evidence


@pytest.fixture
def fixture(monkeypatch):
    engine=create_engine("sqlite://",poolclass=StaticPool,connect_args={"check_same_thread":False})
    for model in (BusinessEventModel,TaskModel):
        model.__table__.create(engine)
    monkeypatch.setattr(db,"SessionLocal",sessionmaker(bind=engine,expire_on_commit=False))
    app=Flask(__name__);app.register_blueprint(owner_web.bp,url_prefix="/api");app.register_blueprint(mcp.bp,url_prefix="/api")
    auth=Mock(return_value=True);monkeypatch.setattr(owner_web,"_auth",auth)
    monkeypatch.setenv("OS_API_KEY","fixture-api")
    monkeypatch.delenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED",raising=False)
    event,_,ctx,policy,_=evidence()
    eid=str(uuid.uuid4());event["id"]=eid
    ctx["governing_spec"]=policy
    ctx["as_of_date_il"]="2027-01-01"
    policy["revision"]="1.21";event["output"]["public_opportunity_research"]["source_revision"]="1.21"
    research=event["output"]["public_opportunity_research"]
    base=research["candidates"][0]
    candidates=[]
    for axis in ("private_homes","residential_buildings","referral_partners"):
        row=copy.deepcopy(base);row.update(revenue_axis=axis,project_name="New "+axis,
            source_url="https://example.invalid/"+axis,phase1_decision="QUALIFIED",ready_for_approval=False,
            phase1_qa_outcome=None,phase1_missing_gates=["professional_qa_required"],
            commercial_evidence={"scenario":"fixture","contact":"fixture@example.invalid"})
        if axis=="residential_buildings":
            row["verified_public_rfq"]=True
            row["commercial_evidence"]["tender_eligibility_verified"]=False
        row["opportunity_id"]=owner_decisions.opportunity_identity(row)
        candidates.append(row)
    research["candidates"]=candidates
    monkeypatch.setattr("services.integrations.business_source.load_business_context",lambda:ctx)
    monkeypatch.setattr("services.integrations.governing_spec.load_governing_spec",lambda:policy)
    owner=Mock(return_value=None);monkeypatch.setattr(owner_decisions,"opportunity_decision",owner)
    pending=bridge.persist_pending(eid,research,ctx)
    assert pending==bridge.persist_pending(eid,research,ctx)
    event["output"]["ai_specialists"]=pending
    with db.get_session() as session:
        session.add(BusinessEventModel(id=eid,business_id="ashbel",source="scheduled_management",source_event_id="daily-plan:2027-01-01",
            source_ref="fixture",event_type="source.snapshot",occurred_at="2027-01-01T07:00:00Z",
            fingerprint="fixture",facts={},status="analyzed",output=event["output"]))
    yield {"client":app.test_client(),"auth":auth,"owner":owner,"ctx":ctx,"policy":policy,"eid":eid,
           "task_id":pending["task_id"],"monkeypatch":monkeypatch}
    engine.dispose()


def receipt(packet,fail_axis=None):
    ids=packet["phase1_material_digests"]
    verdicts={ident:{"material_sha256":material,"qa_passed":True,"ceo_passed":True,"reason":"Fixture independent evidence checked"} for ident,material in ids.items()}
    if fail_axis:
        ident=next(c["opportunity_id"] for c in packet["packet"]["candidates"] if c["revenue_axis"]==fail_axis)
        verdicts[ident]["qa_passed"]=False
    scopes={}
    for ident,plan in packet["role_plan"].items():
        for phase in ("initial","peer"):
            for role in plan[phase]:
                scopes.setdefault((phase,role),set()).add(ident)
    scopes[("ceo","ceo")]=set(ids);scopes[("qa","qa")]=set(ids)
    artifacts=[]
    for phase in ("initial","peer","ceo","qa"):
        for (p,role),scope in scopes.items():
            if phase!=p: continue
            text=f"Fixture independently reviewed {phase} artifact for {role}; packet {packet['phase1_packet_sha256']}; candidate evidence considered."
            refs=[]
            findings={}
            determinations={}
            if phase=="peer":
                refs=[a["task_ref"] for a in artifacts if a["phase"]=="initial" and a["role"]!=role and set(a["candidate_ids"]) & scope]
                findings={ident:{"outcome":"no_material_improvement","reason":"Fixture reviewed peers and retained evidence-based recommendation"} for ident in scope}
            elif phase in {"ceo","qa"}:
                refs=[a["task_ref"] for a in artifacts]
                determinations={ident:{"material_sha256":ids[ident],"passed":verdicts[ident][phase+"_passed"],
                    "reason":"Fixture role-specific determination"} for ident in scope}
            artifacts.append({"phase":phase,"role":role,"task_ref":"subscription-task-"+packet["task_id"]+"-"+phase+"-"+role,
                "text":text,"sha256":hashlib.sha256(text.encode()).hexdigest(),
                "packet_sha256":packet["phase1_packet_sha256"],"candidate_ids":sorted(scope),
                "responds_to":refs,"peer_findings":findings,"candidate_determinations":determinations})
    return {"packet_sha256":packet["phase1_packet_sha256"],"redacted_packet_sha256":packet["redacted_packet_sha256"],
            "role_plan_sha256":packet["role_plan_sha256"],"challenge":packet["challenge"],
            "artifacts":artifacts,"candidate_verdicts":verdicts}


def get_packet(f):
    r=f["client"].get("/api/owner/subscription-review")
    assert r.status_code==200
    packets=r.json["data"]["packets"]
    assert len(packets)==1
    return packets[0]


def submit(f,r,confirm=True):
    return f["client"].post("/api/owner/subscription-review",json={"task_id":f["task_id"],"receipt":r,
        "confirm_independent_subscription_review":confirm})


def test_actual_owner_route_all_axes_exact_attested_not_provider(fixture):
    f=fixture;p=get_packet(f)
    assert len(p["packet"]["candidates"])==3
    by_axis={c["revenue_axis"]:p["role_plan"][c["opportunity_id"]] for c in p["packet"]["candidates"]}
    assert "engineering" in by_axis["private_homes"]["initial"] and "engineering" not in by_axis["referral_partners"]["initial"]
    assert "legal_tender" in by_axis["residential_buildings"]["initial"] and "legal_tender" not in by_axis["private_homes"]["initial"]
    assert "fixture@example.invalid" not in str(p) and "[redacted email]" in str(p)
    result=submit(f,receipt(p))
    assert result.status_code==200 and len(result.json["data"]["ready_for_approval"])==3
    with db.get_session() as s:
        task=s.get(TaskModel,f["task_id"]);event=s.get(BusinessEventModel,f["eid"])
        assert task.status=="done" and task.output_data["status"]==bridge.MODE
        assert not task.output_data["platform_model_execution_independently_verified"]
        assert "provider_response_id" not in task.output_data
        rowdict={k:getattr(task,k) for k in ("id","type","status","input_data","output_data")}
        e={"id":event.id,"status":event.status,"output":event.output}
        for row in event.output["public_opportunity_research"]["candidates"]:
            assert row["phase1_decision"]=="READY_FOR_APPROVAL"
            assert phase2_handoff.verified_candidate(e,row["opportunity_id"],f["ctx"],f["policy"],rowdict,None,today="2027-01-01")["opportunity_id"]==row["opportunity_id"]
    f["monkeypatch"].setattr(owner_decisions,"opportunity_decision_record",lambda *a:None)
    with db.get_session() as s:
        event=s.get(BusinessEventModel,f["eid"])
        for row in event.output["public_opportunity_research"]["candidates"]:
            view=owner_decisions.project_candidate(row,event_id=event.id)
            result=view["subscription_review"]
            assert result["status"]==bridge.MODE and result["platform_execution_independently_verified"] is False
            assert {a["phase"] for a in result["artifacts"]}=={"initial","peer","ceo","qa"}
            assert all(a["task_ref"] and a["text"] for a in result["artifacts"])
    assert submit(f,receipt(p)).json["data"]["replayed"]
    changed=receipt(p);changed["candidate_verdicts"][next(iter(changed["candidate_verdicts"]))]["reason"]="Changed receipt evidence"
    assert submit(f,changed).status_code==409


@pytest.mark.parametrize("failure",["unauth","confirmation","digest","role_overlap","missing_role","candidate_missing","material","snapshot","policy","owner_reject","peer_refs","peer_reason","wrong_scope","pii","secret","qa_mismatch","phase_order","source_day"])
def test_invalid_or_stale_review_never_promotes(fixture,failure):
    f=fixture;p=get_packet(f);r=receipt(p)
    if failure=="unauth":f["auth"].return_value=False
    elif failure=="digest":r["packet_sha256"]="bad"
    elif failure=="role_overlap":r["artifacts"][1]["task_ref"]=r["artifacts"][0]["task_ref"]
    elif failure=="missing_role":r["artifacts"].pop()
    elif failure=="candidate_missing":r["candidate_verdicts"].pop(next(iter(r["candidate_verdicts"])))
    elif failure=="material":r["candidate_verdicts"][next(iter(r["candidate_verdicts"]))]["material_sha256"]="bad"
    elif failure=="snapshot":f["ctx"]["snapshot_sha256"]="changed"
    elif failure=="policy":f["policy"]["revision"]="1.22"
    elif failure=="owner_reject":f["owner"].return_value="REJECT"
    elif failure=="peer_refs":next(a for a in r["artifacts"] if a["phase"]=="peer")["responds_to"]=[]
    elif failure=="peer_reason":next(iter(next(a for a in r["artifacts"] if a["phase"]=="peer")["peer_findings"].values()))["reason"]=""
    elif failure=="wrong_scope":next(a for a in r["artifacts"] if a["role"]=="legal_tender")["candidate_ids"]=list(p["phase1_material_digests"])
    elif failure in {"pii","secret"}:
        a=r["artifacts"][0];a["text"]+=" fixture@example.invalid" if failure=="pii" else " api_key=fixture-secret-key-123"
        a["sha256"]=hashlib.sha256(a["text"].encode()).hexdigest()
    elif failure=="qa_mismatch":r["candidate_verdicts"][next(iter(r["candidate_verdicts"]))]["qa_passed"]=False
    elif failure=="phase_order":r["artifacts"][0],r["artifacts"][-1]=r["artifacts"][-1],r["artifacts"][0]
    elif failure=="source_day":
        with db.get_session() as session:
            event=session.get(BusinessEventModel,f["eid"]);out=copy.deepcopy(event.output)
            out["public_opportunity_research"]["candidates"][0]["source_checked_at"]="2026-12-31T07:00:00Z"
            event.output=out
    assert submit(f,r,confirm=failure!="confirmation").status_code in (400,401,409)
    with db.get_session() as s:
        assert s.get(TaskModel,f["task_id"]).status==bridge.PENDING
        assert all(r["phase1_decision"]=="QUALIFIED" for r in s.get(BusinessEventModel,f["eid"]).output["public_opportunity_research"]["candidates"])


def test_per_candidate_veto_does_not_blanket_reject(fixture):
    f=fixture;p=get_packet(f)
    assert len(submit(f,receipt(p,"private_homes")).json["data"]["ready_for_approval"])==2
    with db.get_session() as s:
        rows=s.get(BusinessEventModel,f["eid"]).output["public_opportunity_research"]["candidates"]
        assert next(r for r in rows if r["revenue_axis"]=="private_homes")["phase1_decision"]=="HOLD"
        assert sum(r["phase1_decision"]=="READY_FOR_APPROVAL" for r in rows)==2


def test_mcp_existing_auth_read_only_default_and_explicit_orchestrator_gate(fixture):
    f=fixture;client=f["client"]
    def rpc(name,args=None,key=True):
        return client.post("/api/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":name,"arguments":args or {}}},
            headers={"X-API-Key":"fixture-api"} if key else {})
    assert rpc("get_pending_subscription_review",key=False).status_code==401
    packet=get_packet(f)
    assert rpc("get_pending_subscription_review").json["result"]
    args={"task_id":f["task_id"],"receipt":receipt(packet),"confirm_independent_subscription_review":True}
    assert rpc("submit_subscription_review",args).json["error"]["message"]=="subscription_orchestrator_not_activated"
    f["monkeypatch"].setenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","true")
    result=rpc("submit_subscription_review",args)
    assert result.json["result"]


def test_subscription_receipt_reused_only_same_material_fresh_native_gates(fixture):
    f=fixture;p=get_packet(f)
    assert submit(f,receipt(p)).status_code==200
    with db.get_session() as s:
        event=s.get(BusinessEventModel,f["eid"])
        research=copy.deepcopy(event.output["public_opportunity_research"])
    for row in research["candidates"]:
        row.update(phase1_decision="QUALIFIED",ready_for_approval=False)
    # Fresh deterministic event, unchanged material; no new AI invocation.
    assert len(owner_decisions.phase1_reuse_and_prioritize(research,f["ctx"],"fresh-event"))==3
    for row in research["candidates"]:
        row.update(phase1_decision="QUALIFIED",ready_for_approval=False)
    research["candidates"][0]["approval_draft"]="Changed material requiring separate review"
    assert len(owner_decisions.phase1_reuse_and_prioritize(research,f["ctx"],"fresh-event-2"))==2
    with db.get_session() as s:
        task=s.get(TaskModel,f["task_id"]);out=copy.deepcopy(task.output_data)
        out["receipt"]["artifacts"][0]["text"]="Tampered";task.output_data=out
    for row in research["candidates"]:
        row.update(phase1_decision="QUALIFIED",ready_for_approval=False)
    assert not owner_decisions.phase1_reuse_and_prioritize(research,f["ctx"],"fresh-event-3")


def test_current_day_gate_blocks_pending_and_submission_even_unchanged_packet(fixture,monkeypatch):
    f=fixture;p=get_packet(f)
    monkeypatch.setattr(bridge,"_current_source_day",lambda _:False)
    assert not f["client"].get("/api/owner/subscription-review").json["data"]["packets"]
    assert submit(f,receipt(p)).status_code==409
    with db.get_session() as s:
        assert s.get(TaskModel,f["task_id"]).status==bridge.PENDING


def test_tender_role_change_alters_material_identity():
    row={"opportunity_id":"fixture","verified_public_rfq":False}
    assert owner_decisions.phase1_material_digest(row,"1.21")!=owner_decisions.phase1_material_digest({**row,"verified_public_rfq":True},"1.21")


def test_cross_packet_artifact_replay_and_text_rewrap_rejected(fixture):
    f=fixture;p=get_packet(f)
    with db.get_session() as s:
        event=s.get(BusinessEventModel,f["eid"])
        out=copy.deepcopy(event.output)
    assert submit(f,receipt(p)).status_code==200
    eid=str(uuid.uuid4())
    second=bridge.persist_pending(eid,out["public_opportunity_research"],f["ctx"])
    out["ai_specialists"]=second
    with db.get_session() as s:
        s.add(BusinessEventModel(id=eid,business_id="ashbel",source="scheduled_management",
            source_event_id="fixture-second-"+eid,source_ref="fixture",event_type="source.snapshot",
            occurred_at="2027-01-01T07:01:00Z",fingerprint="fixture",facts={},status="analyzed",output=out))
    packet=next(r for r in bridge.pending_packets()["packets"] if r["task_id"]==second["task_id"])
    assert packet["challenge"]!=p["challenge"]
    f2={**f,"task_id":second["task_id"]}
    rewrapped=receipt(packet)
    assert submit(f2,rewrapped).status_code==409
    # Changing the external reference does not make identical old text new evidence.
    for artifact in rewrapped["artifacts"]:
        artifact["task_ref"]="new-"+artifact["task_ref"]
        artifact["responds_to"]=["new-"+r for r in artifact["responds_to"]]
    assert submit(f2,rewrapped).status_code==409
    with db.get_session() as s:
        assert s.get(TaskModel,second["task_id"]).status==bridge.PENDING
        assert not any(c["phase1_decision"]=="READY_FOR_APPROVAL" for c in
            s.get(BusinessEventModel,eid).output["public_opportunity_research"]["candidates"])
        claims=s.query(TaskModel).filter_by(type="subscription_artifact_identity").all()
        assert len(claims)==2*len(rewrapped["artifacts"])
    f["policy"]["revision"]="changed"
    assert submit(f,receipt(p)).status_code==409


def test_pending_fifo_filters_stale_before_limit(fixture):
    f=fixture
    with db.get_session() as s:
        current=s.get(TaskModel,f["task_id"])
        for i in range(65):
            data=copy.deepcopy(current.input_data)
            data["event_id"]=str(uuid.uuid4())
            s.add(TaskModel(id=str(uuid.uuid4()),type=bridge.TYPE,action="review_exact_source_packet",
                status=bridge.PENDING,input_data=data))
    result=bridge.pending_packets()
    assert result["stale_or_unverified_count"]==65 and result["eligible_count"]==1
    assert result["packets"][0]["task_id"]==f["task_id"]
