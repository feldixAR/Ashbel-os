import copy,datetime as dt,hashlib,uuid
from zoneinfo import ZoneInfo
from services.business_events import runtime as rt, subscription_review as bridge
from services.business_events.general_subscription_review import owner_overview_reviews
from services.storage.db import create_all_tables,get_session
from services.storage.models.business_event import BusinessEventModel
from tests.test_business_events import context,envelope,database
from unittest.mock import Mock
import pytest

def test_general_management_packet_peer_ceo_qa_receipt_and_readback(monkeypatch):
    from services.business_events import ai_specialists
    create_all_tables()
    day=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    source=context();spec={"health":"read_ok","revision":"general-fixture"}
    source.update(as_of_date_il=day,source_freshness="verified_same_version",source_version="10",
                  governing_spec=spec,lead_review={"identified_records":5})
    source["actions"][0]["evidence"]["snapshot_sha256"]=source["snapshot_sha256"]
    provider=Mock(side_effect=AssertionError("no paid provider"))
    monkeypatch.setattr(ai_specialists,"run_for_owner_review",provider)
    data=envelope("general-"+uuid.uuid4().hex)
    data.update(event_type="source.snapshot",source_ref="ashbelos:owner-console",
        facts={"review_scope":"portfolio","snapshot_sha256":source["snapshot_sha256"],
               "spec_revision":spec["revision"],"owner_question":"איך לשפר רווחיות ולבדוק ספקים?",
               "owner_review_refs":[source["actions"][0]["evidence"]["range"]]})
    eid=rt.ingest_event(data)["id"]
    result=rt.process_event(eid,context=source)
    assert result["status"]=="analyzed",result
    out=rt.get_event(eid)["output"]
    assert out["ai_specialists"]["status"]==bridge.PENDING,out["ai_specialists"]
    monkeypatch.setattr("services.integrations.business_source.load_business_context",lambda:source)
    monkeypatch.setattr("services.integrations.governing_spec.load_governing_spec",lambda:spec)
    packet=next(p for p in bridge.pending_packets()["packets"] if p["event_id"]==eid)
    assert packet["scope_kind"]=="general_ceo_review" and packet["packet"]["owner_question"]
    assert not packet.get("phase1_material_digests")
    assert owner_overview_reviews(source,spec)[0]["status"]==bridge.PENDING
    plan=packet["role_plan"]
    artifacts=[]
    for phase,roles in [("initial",plan["initial"]),("peer",plan["peer"]),("ceo",["ceo"]),("qa",["qa"])]:
        for role in roles:
            refs=([a["task_ref"] for a in artifacts if a["phase"]=="initial" and a["role"]!=role] if phase=="peer" else
                  [a["task_ref"] for a in artifacts] if phase in {"ceo","qa"} else [])
            text=f"Source-bound professional review fixture {phase} {role}; no external action."
            artifacts.append({"phase":phase,"role":role,"task_ref":f"fixture:{phase}:{role}","text":text,
              "sha256":hashlib.sha256(text.encode()).hexdigest(),"packet_sha256":packet["packet_sha256"],
              "responds_to":refs,"passed":True if phase in {"ceo","qa"} else None,"reason":"Fixture evidence was independently considered."})
    receipt={k:packet[k] for k in ("packet_sha256","role_plan_sha256","challenge")}
    receipt["artifacts"]=artifacts
    broken=copy.deepcopy(receipt)
    next(a for a in broken["artifacts"] if a["phase"]=="peer")["responds_to"]=[]
    with pytest.raises(ValueError,match="dependency"):
        bridge.submit_review(packet["task_id"],broken,attested_by="authenticated_owner",confirmed=True)
    original=source["snapshot_sha256"];source["snapshot_sha256"]="changed"
    with pytest.raises(ValueError,match="stale"):
        bridge.submit_review(packet["task_id"],receipt,attested_by="authenticated_owner",confirmed=True)
    source["snapshot_sha256"]=original
    saved=bridge.submit_review(packet["task_id"],receipt,attested_by="authenticated_owner",confirmed=True)
    assert saved["status"]==bridge.MODE and saved["review"]["passed"]
    assert not saved["platform_model_execution_independently_verified"]
    assert not saved["external_execution"] and saved["railway_inference_calls"]==0
    assert bridge.submit_review(packet["task_id"],receipt,attested_by="authenticated_owner",confirmed=True)["replayed"]
    ui=owner_overview_reviews(source,spec)
    assert ui[0]["review"]["passed"] and ui[0]["review"]["ceo_advice"]
    decision=rt.get_event(eid)["output"]["ceo_decision"]
    assert decision["department_deliberation"]["new_ceo_model_decision"] is False
    assert "phase1_ready_for_approval" not in decision
    source["governing_spec"]["revision"]="changed"
    with pytest.raises(ValueError,match="stale"):
        bridge.submit_review(packet["task_id"],receipt,attested_by="authenticated_owner",confirmed=True)
    provider.assert_not_called()
