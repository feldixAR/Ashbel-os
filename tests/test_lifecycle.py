"""Synthetic-only post-sale gate; no network/CRM access."""
import ast
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.business_events.lifecycle import (
    STAGES, FIXTURE_PREFIX, evaluate_synthetic_lifecycle, live_lifecycle_hold,
)

LEAD = "SYNTHETIC-TEST-001"
def ref(name):
    return FIXTURE_PREFIX + name

def stamp(day):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day)).isoformat()

def fixture():
    proofs = (
        dict(crm_row_ref=ref("row"), source_ref=ref("source")),
        dict(approved_spec_ref=ref("spec"), quote_ref=ref("quote"),
             quote_qa_ref=ref("qa"), spec_version="s1", quote_version="q1",
             sale_net_agorot=10000000, sale_gross_agorot=11800000),
        dict(signed_contract_ref=ref("contract"), payment_schedule_ref=ref("terms"),
             contract_version="c1", contract_gross_agorot=11800000,
             deposit_required_agorot=4000000, deposit_paid_agorot=4000000,
             deposit_receipt_ref=ref("deposit")),
        dict(supplier_scope_ref=ref("scope"), supplier_qualification_ref=ref("supplier"),
             installer_qualification_ref=ref("installer"), cost_and_terms_ref=ref("cost-terms"),
             warranty_split_ref=ref("warranty-split"), cashflow_source_ref=ref("cashflow"),
             opening_agorot=4000000, reserve_agorot=500000,
             payment_order=[dict(at=stamp(4), direction="payment", amount_agorot=2000000, ref=ref("p1")),
                            dict(at=stamp(5), direction="receipt", amount_agorot=5000000, ref=ref("p2")),
                            dict(at=stamp(6), direction="payment", amount_agorot=3000000, ref=ref("p3"))]),
        dict(signed_measurements_ref=ref("measure"), factory_scope_ref=ref("factory"),
             release_ref=ref("release"), production_complete_ref=ref("production"),
             measurements_approved_at=stamp(3), production_released_at=stamp(4)),
        dict(goods_receipt_ref=ref("receipt"), quantity_quality_ref=ref("receipt-qa")),
        dict(installation_report_ref=ref("install"), installation_qa_ref=ref("install-qa")),
        dict(signed_handover_ref=ref("handover"), warranty_ref=ref("warranty"),
             defect_report_ref=ref("defects"), unresolved_defects=0),
        dict(payments=[dict(ref=ref("deposit"), gross_agorot=4000000),
                       dict(ref=ref("final-payment"), gross_agorot=7800000)],
             costs=[dict(ref=ref("production-cost"), net_agorot=6000000),
                    dict(ref=ref("install-cost"), net_agorot=1000000)],
             reconciled_collection_ref=ref("reconciliation"), complete_cost_ledger_ref=ref("cost-ledger")),
    )
    result=[]
    for step,(stage,evidence) in enumerate(zip(STAGES,proofs)):
        if step>=2:
            evidence.update(spec_version="s1",quote_version="q1")
        if step>=3:
            evidence.update(contract_version="c1")
        result.append(dict(event_id=ref("event-"+stage),occurred_at=stamp(step),
                           lead_id=LEAD,stage=stage,evidence=evidence))
    return result

def evaluate(events): return evaluate_synthetic_lifecycle(LEAD, events)

def test_full_fixture():
    result=evaluate(fixture())
    assert result["status"]=="fixture_pass"
    assert result["fixture_collected_gross_agorot"]==11800000
    assert result["fixture_contribution_net_agorot"]==3000000
    assert not (result["business_acceptance"] or result["external_execution"] or result["source_write"])

def test_each_stage_blocks_skipping():
    for skip in range(len(STAGES)-1):
        r=fixture()
        r.pop(skip)
        result=evaluate(r)
        assert result["status"]=="hold"
        assert result["reason"]=="stage_out_of_order"

def test_version_conflict():
    for idx,key in [(2,"quote_version"),(3,"contract_version"),(6,"spec_version")]:
        f=fixture(); f[idx]["evidence"][key]="different"
        assert evaluate(f)["reason"].endswith("version_conflict")

def test_idempotent_replay_and_conflict():
    f=fixture(); f.insert(4,copy.deepcopy(f[2]))
    assert evaluate(f)["duplicate_events"]==1
    assert evaluate(f)["status"]=="fixture_pass"
    f[4]["evidence"]["deposit_paid_agorot"]+=1
    assert evaluate(f)["reason"]=="source_event_conflict"

def test_missing_final_collection_evidence():
    f=fixture();del f[-1]["evidence"]["reconciled_collection_ref"]
    assert evaluate(f)["status"]=="hold"
    f=fixture(); f[-1]["evidence"]["payments"][-1]["ref"]="a customer's unverified text"
    assert evaluate(f)["reason"]=="financial_ledger_missing_or_duplicate"

def test_partial_payment_and_duplicate_payment_ref():
    f=fixture(); f[-1]["evidence"]["payments"][-1]["gross_agorot"]-=1
    assert evaluate(f)["reason"]=="collection_incomplete_or_overpaid"
    f=fixture(); f[-1]["evidence"]["payments"][-1]["ref"]=ref("deposit")
    assert evaluate(f)["reason"]=="financial_ledger_missing_or_duplicate"

def test_missing_deposit_or_cashflow():
    f=fixture();f[2]["evidence"]["deposit_receipt_ref"]=None
    assert evaluate(f)["status"]=="hold"
    f=fixture();f[3]["evidence"]["payment_order"][0]["amount_agorot"]=4000000
    assert evaluate(f)["status"]=="hold"
    f=fixture(); f[3]["evidence"]["payment_order"][1]["ref"]=ref("p1")
    assert evaluate(f)["status"]=="hold"

def test_unresolved_defects_and_measurement_gate():
    f=fixture(); f[7]["evidence"]["unresolved_defects"]=1
    assert evaluate(f)["status"]=="hold"
    f=fixture();f[4]["evidence"]["measurements_approved_at"]=stamp(5)
    assert evaluate(f)["status"]=="hold"

def test_no_production_evidence_or_acceptance_from_customer_input():
    f=fixture()
    assert evaluate_synthetic_lifecycle("BIL-REAL", f)["reason"]=="not_isolated_fixture"
    f[0]["lead_id"]="BIL-REAL"
    assert evaluate(f)["reason"]=="identity_or_source_mismatch"
    gate=live_lifecycle_hold()
    assert gate["status"]=="hold_unverified_evidence"
    assert gate["stage"] is None and gate["collected_ils"] is None

def test_deal_review_integration_is_read_only_and_ignores_facts():
    # Execute the exact owner-review function in isolation, without SQLAlchemy,
    # provider or storage imports. Full runtime integration remains CI scope.
    runtime_path=ROOT/"services/business_events/runtime.py"
    tree=ast.parse(runtime_path.read_text())
    node=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name=="_owner_review")
    namespace={}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(runtime_path),"exec"),namespace)
    item=dict(subject="Synthetic deal",disposition="actionable",status="quote sent",action="internal follow-up",
              owner="owner",due="pending",kind="customer")
    ctx={"snapshot_sha256":"hash","actions":[item]}
    original=copy.deepcopy(ctx)
    event={"facts":{"snapshot_sha256":"hash","work_item_subject":item["subject"],
                    "lifecycle_gate":{"status":"verified","collected_ils":99999},
                    "proofs":fixture()}}
    decision=namespace["_owner_review"](event,ctx,{})
    assert decision["lifecycle_gate"]==live_lifecycle_hold()
    assert "HOLD" in decision["review_message"]
    assert decision["next_action"]["execution"]=="internal_review_only"
    assert ctx==original

def test_independent_qa_rejects_lifecycle_promotion():
    from types import SimpleNamespace
    departments_path=ROOT/"services/business_events/departments.py"
    tree=ast.parse(departments_path.read_text())
    supplier=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name=="supplier_prices")
    cls=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=="DepartmentExpert")
    analyze=next(x for x in cls.body if isinstance(x,ast.FunctionDef) and x.name=="analyze")
    ns={}
    exec(compile(ast.Module(body=[supplier,analyze],type_ignores=[]),str(departments_path),"exec"),ns)
    item={"subject":"Synthetic deal"}
    event={"id":"fixture","source":"owner_review","event_type":"source.snapshot",
           "source_ref":"fixture-reference","fingerprint":"fixture-hash",
           "facts":{"work_item_subject":item["subject"]}}
    context={"actions":[item],"snapshot_sha256":"fixture-context","capacity_state":"unknown"}
    department_result={"pmo":{"mode":"native_deterministic","evidence":{"source_ref":"fixture"}}}
    decision={"review_scope":"deal","code":"owner_deal_review","executed_external_action":False,
              "collected_ils":None,"next_action":{"execution":"internal_review_only","work_item":item},
              "lifecycle_gate":live_lifecycle_hold()}
    def audit(d):
        return ns["analyze"](SimpleNamespace(role="auditor"),event,context,
                             {"departments":department_result,"ceo_decision":d})
    assert audit(decision)["passed"]
    altered=copy.deepcopy(decision)
    altered["lifecycle_gate"]["status"]="verified"
    altered["lifecycle_gate"]["collected_ils"]=10
    assert "unverified_lifecycle_promotion" in audit(altered)["violations"]


def _canonical_fixture_row(note="", **kwargs):
    row={"_row":857,"מזהה ליד":LEAD,
         "שם הלקוח":"Isolated fixture",
         "סטטוס":"מעקב","פעולה הבאה":"future internal",
         "סיכום ומעקב":"דיווח עמית: המפקח אישר שקיבל את ההצעה. אין אישור מחיר/מפרט.",
         "מצב הצעת מחיר":"14.12 — המפקח אישר קבלת ההצעה; אין אישור מפרט או מחיר.",
         "סכום הצעה":"64000","קישור לתיקיית לקוח":"fixture-file-folder",
         "הערות / מעקב מקור":note}
    row.update(kwargs)
    return row


def _canonical_doc(value):
    import hashlib
    token=hashlib.sha256(value.encode()).hexdigest()
    return "drive:"+token[:20]+"@"+token


def _attest_fixture(records):
    import json
    from services.business_events.lifecycle import MARKER,_hash
    def convert(v):
        if isinstance(v,dict):
            return {k:convert(x) for k,x in v.items()}
        if isinstance(v,list):
            return [convert(x) for x in v]
        if isinstance(v,str) and v.startswith(FIXTURE_PREFIX):
            return _canonical_doc(v)
        return v
    out=[]
    for event in records:
        event=convert(copy.deepcopy(event))
        event["event_id"]="ASIF-LIFECYCLE-"+event["stage"]+"-00012345"
        event["row"]=857
        event["qa"]={"role":"independent_chatgpt_qa","outcome":"pass",
                     "review_ref":_canonical_doc("qa-"+event["stage"]),
                     "reviewed_at":event["occurred_at"],"record_sha256":_hash(event)}
        out.append(MARKER+json.dumps(event, ensure_ascii=False))
    return "\n".join(out)


def _canonical_evaluate(note="", **kwargs):
    from services.business_events.lifecycle import canonical_lifecycle
    return canonical_lifecycle(_canonical_fixture_row(note,**kwargs),"canonical-sheet-fixture-id",
                               "a"*64,stamp(30),snapshot_complete=True)


def test_canonical_row_early_milestone_no_claim():
    result=_canonical_evaluate()
    assert result["row"]==857 and result["stage"]=="quote_reported_received"
    assert result["next_gate"]=="spec_quote" and result["collected_ils"] is None
    # W is a canonical report, not merely the presence of a historical string.
    for val in ("לא נשלחה", "המפקח לא אישר קבלת ההצעה", "טרם אישר קבלת ההצעה",
                "לא בטוח שההצעה נשלחה", "טיוטה מוכנה לשליחה", "הצעה נשלחה אך אין קבלה"):
        assert _canonical_evaluate(**{"מצב הצעת מחיר":val})["stage"]=="lead_recorded"
    assert _canonical_evaluate(**{"סיכום ומעקב":"לא ידוע אם קיבל"})["stage"]=="lead_recorded"
    assert _canonical_evaluate(**{"מצב הצעת מחיר":"14.12 — המפקח אישר קבלת ההצעה מ־09.12 (64,000 ₪ לפני מע״מ); בתחילת בנייה. אין אישור מפרט או מחיר.",
        "סיכום ומעקב":"[RECEIPT] דיווח בעלים: המפקח אמר שהוא בתחילת הבנייה, אישר שקיבל את ההצעה והודה. אין אישור מחיר/מפרט, חוזה, גבייה או מועד לקוח מוסכם. תאריך/ערוץ ההתקשרות לא נמסרו."})["stage"]=="quote_reported_received"


def test_canonical_order_and_qa_receipts():
    f=fixture()[1:]
    partial=_canonical_evaluate(_attest_fixture(f[:1]))
    assert partial["attested_candidate_stage"]=="spec_quote"
    assert partial["stage"]=="quote_reported_received"
    assert partial["next_gate"]=="contract_deposit"
    done=_canonical_evaluate(_attest_fixture(f))
    assert done["status"]=="qa_attested_chain_complete"
    assert done["attested_candidate_stage"]=="collection_profit" and done["next_gate"] is None
    assert done["stage"]=="quote_reported_received"
    assert done["qa_attested_contribution_net_agorot"]==3000000
    assert done["collected_ils"] is None and done["verified_contractor_profit_ils"] is None
    assert done["source_write"] is False and done["external_execution"] is False
    # Same proof replay accepted, conflict/permission cannot advance.
    replay=_canonical_evaluate(_attest_fixture(f[:1])+"\n"+_attest_fixture(f[:1]))
    assert replay["duplicate_events"]==1
    changed=copy.deepcopy(f[:1])
    changed[0]["evidence"]["quote_version"]="q2"
    conflict=_canonical_evaluate(_attest_fixture(f[:1])+"\n"+_attest_fixture(changed))
    assert conflict["status"]=="hold_attestation_invalid"
    assert conflict["reason"]=="source_event_conflict"
    skipped=_canonical_evaluate(_attest_fixture(f[1:]))
    assert skipped["status"]=="hold_attestation_invalid"
    assert skipped["reason"]=="stage_out_of_order"
    tampered=_attest_fixture(f[:1]).replace('"outcome": "pass"','"outcome": "hold"')
    assert _canonical_evaluate(tampered)["status"]=="hold_attestation_invalid"
    assert _canonical_evaluate("owner text: verified profit 999999")["stage"]=="quote_reported_received"


def test_source_adapter_and_management_receipt_full_canonical_fixture():
    # Actual snapshot parser + runtime _owner_review + persisted receipt renderer.
    # The fixture is isolated in memory with no provider or CRM write, not a fake
    # record created in the user's CRM.
    from services.integrations.business_source import interpret_snapshot, WORK_HEADERS, context_plan
    from scheduler.management_review import _background_evidence
    row=_canonical_fixture_row(_attest_fixture(fixture()[1:]))
    headers=[k for k in row if k!="_row"]
    values=[headers]+[[]]*855+[[row[k] for k in headers]]
    coverage={"לידים":{"rows":857,"cols":len(headers),"range_count":1,"sha256":"b"*64},
              "תור עבודה":{"rows":3,"cols":8,"range_count":1,"sha256":"c"*64},
              "לוח בקרה":{"rows":3,"cols":8,"range_count":1,"sha256":"d"*64}}
    payload={"valueRanges":[{"values":values},{"values":[list(WORK_HEADERS),["מעקבי לידים"]]}, {"values":[]}],
             "verified_coverage":coverage,"snapshot_sha256":"a"*64,"source_version":"sha256:"+"a"*64,
             "source_ranges":["לידים","תור עבודה","לוח בקרה"]}
    context=interpret_snapshot(payload,"canonical-sheet-fixture-id",stamp(30))
    gate=context["lifecycle_by_lead"][LEAD]
    assert gate["row"]==857 and gate["stage"]=="quote_reported_received"
    assert gate["status"]=="qa_attested_chain_complete"
    runtime_path=ROOT/"services/business_events/runtime.py"
    tree=ast.parse(runtime_path.read_text())
    node=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name=="_owner_review")
    namespace={}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(runtime_path),"exec"),namespace)
    facts={"snapshot_sha256":"a"*64,"source_version":"sha256:"+"a"*64,
           "spec_revision":"fixture-spec","tab_digests":{k:v["sha256"] for k,v in coverage.items()},
           "lead_review":context["lead_review"],"review_scope":"deal_priorities",
           "lifecycle_summary":{"financial_recognition":True}}
    decision=namespace["_owner_review"]({"facts":facts},context,context_plan(context))
    summary=decision["lifecycle_summary"]
    assert summary["rows_scanned"]==1
    assert summary["samples"][0]["row"]==857
    assert summary["samples"][0]["status"]=="qa_attested_chain_complete"
    assert summary["financial_recognition"] is False
    stored={"status":"analyzed","trace_id":"fixture-trace","facts":facts,
            "output":{"source_fingerprint":"a"*64,"independent_auditor":{"passed":True},
                      "external_execution":False,"departments":{"pmo":{}},
                      "ceo_decision":decision}}
    receipt=_background_evidence(stored)
    assert receipt["lifecycle_review"]["samples"][0]["row"]==857
    assert receipt["lifecycle_review"]["financial_recognition"] is False
    assert "qa_attested_collected_gross_agorot" not in str(receipt)
    assert LEAD not in str(receipt)


def test_lifecycle_canonical_snapshot_inbox_and_independent_qa(monkeypatch):
    import os
    import pytest
    os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
    os.environ.setdefault("ENV", "test")
    from services.business_events import runtime as rt
    from services.integrations.business_source import interpret_snapshot, WORK_HEADERS
    from services.storage.db import create_all_tables, engine, get_session
    from services.storage.models.business_event import BusinessEventModel
    from services.storage.models.task import TaskModel
    if engine.url.get_backend_name() != "sqlite" or engine.url.database != ":memory:":
        pytest.fail("Lifecycle E2E requires isolated in-memory SQLite.")
    monkeypatch.setenv("BUSINESS_ID", "ashbel")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED", "false")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED", "false")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_WRITEBACK_ENABLED", "false")
    create_all_tables()
    with get_session() as session:
        session.query(BusinessEventModel).delete()
        session.query(TaskModel).filter_by(type="business_event_department").delete()

    row = _canonical_fixture_row(_attest_fixture(fixture()[1:]))
    headers = [k for k in row if k != "_row"]
    coverage = {"לידים":{"rows":857,"cols":len(headers),"range_count":1,"sha256":"b"*64},
                "תור עבודה":{"rows":3,"cols":8,"range_count":1,"sha256":"c"*64},
                "לוח בקרה":{"rows":3,"cols":8,"range_count":1,"sha256":"d"*64}}
    payload = {"valueRanges":[{"values":[headers]+[[]]*855+[[row[k] for k in headers]]},
                              {"values":[list(WORK_HEADERS),["מעקבי לידים"]]}, {"values":[]}],
               "verified_coverage":coverage,"snapshot_sha256":"a"*64,
               "source_version":"sha256:"+"a"*64,
               "source_ranges":["לידים","תור עבודה","לוח בקרה"]}
    context = interpret_snapshot(payload, "canonical-sheet-fixture-id", stamp(30))
    assert context["lifecycle_by_lead"][LEAD]["status"] == "qa_attested_chain_complete"
    event = {"source":"synthetic_lifecycle","source_event_id":"isolated-lifecycle-1",
             "event_type":"source.snapshot","source_ref":"canonical-sheet-fixture-id",
             "occurred_at":stamp(30),"facts":{"snapshot_sha256":"a"*64,"review_scope":"deal_priorities",
                 "review_roles":[], "lifecycle_summary":{"financial_recognition":True}}}
    event_id = rt.ingest_event(event)["id"]
    assert rt.process_event(event_id, context=context)["status"] == "analyzed"
    stored = rt.get_event(event_id)
    out = stored["output"]
    assert out["independent_auditor"]["passed"] is True
    assert out["external_execution"] is False
    assert out["source_writeback"]["status"] == "not_attempted"
    summary = out["ceo_decision"]["lifecycle_summary"]
    assert summary["samples"][0]["row"] == 857
    assert summary["samples"][0]["status"] == "qa_attested_chain_complete"
    assert summary["financial_recognition"] is False
    assert out["ceo_decision"]["collected_ils"] is None
    assert rt.ingest_event(event)["duplicate"] is True
    assert rt.process_event(event_id, context=context)["status"] == "not_claimed"
    with get_session() as session:
        assert session.query(BusinessEventModel).count() == 1
        assert session.query(TaskModel).filter_by(trace_id=stored["trace_id"]).count() == len(out["departments"])+1


def test_owner_lifecycle_view_never_promotes_attestations_or_reported_proposal_to_money():
    from services.business_events.lifecycle import owner_lifecycle_view
    gate = _canonical_evaluate(_attest_fixture(fixture()[1:]))
    context = {"health":"read_ok", "source_freshness":"verified_same_version",
               "snapshot_sha256":"a"*64, "lifecycle_by_lead":{LEAD:gate}}
    view = owner_lifecycle_view(context, LEAD)
    assert view["recorded_stage"] == "quote_reported_received"
    assert view["candidate_stage"] == "collection_profit"
    assert view["next_gate"] == "independent_document_verification"
    assert view["source_ref"] == "'לידים'!Z857"
    assert view["financial_recognition"] is False and view["collected_ils"] is None
    assert view["verified_contractor_profit_ils"] is None
    assert "qa_attested_contribution_net_agorot" not in view
    portfolio = owner_lifecycle_view(context)
    assert portfolio["rows_scanned"] == 1
    assert portfolio["attested_candidate_counts"] == {"collection_profit":1}
    assert portfolio["collected_ils"] is None
    assert owner_lifecycle_view({**context,"source_freshness":"not_verified"},LEAD)["status"] == "blocked"
    assert owner_lifecycle_view(context,"UNKNOWN")["status"] == "blocked"


def test_owner_invalid_attested_gate_requires_verification_not_release():
    from services.business_events.lifecycle import owner_lifecycle_view
    gate = _canonical_evaluate(_attest_fixture(fixture()[2:]))
    result = owner_lifecycle_view({"health":"read_ok","source_freshness":"verified_same_version",
             "snapshot_sha256":"a"*64,"lifecycle_by_lead":{LEAD:gate}},LEAD)
    assert result["candidate_stage"] is None
    assert result["next_gate"] == "independent_document_verification"
    assert result["financial_recognition"] is False and result["external_execution"] is False


def test_last_attested_stage_manifest_and_independent_byte_comparison():
    from services.business_events.lifecycle import (lifecycle_document_manifest,
        verify_lifecycle_document_manifest)
    import hashlib
    folder = "canonical-customer-folder-12345"
    row = _canonical_fixture_row(_attest_fixture(fixture()[1:]), **{
        "קישור לתיקיית לקוח":"https://drive.google.com/drive/folders/"+folder})
    gate = _canonical_evaluate(row["הערות / מעקב מקור"])
    manifest = lifecycle_document_manifest(row, stamp(30), gate)
    assert manifest["stage"]=="collection_profit" and manifest["folder_id"]==folder
    # These are the exact isolated document bytes hashed by _canonical_doc.
    values = [ref(n) for n in ("deposit","final-payment","production-cost","install-cost","reconciliation","cost-ledger")]
    values.append("qa-collection_profit")
    by_id={hashlib.sha256(v.encode()).hexdigest()[:20]:v.encode() for v in values}
    calls=[]
    def read(file_id, folder_id):
        assert folder_id==folder
        calls.append(file_id)
        content=by_id[file_id]
        return {"status":"read_ok","folder_verified":True,"bytes":len(content),"version":"1",
                "sha256":hashlib.sha256(content).hexdigest()}
    result=verify_lifecycle_document_manifest(manifest,read)
    assert result["status"]=="source_bytes_matched" and result["verified_count"]==len(manifest["refs"])
    assert len(calls)==len(set(calls))
    assert result["financial_recognition"] is False and result["business_acceptance"] is False
    assert result["source_write"] is False and result["external_execution"] is False
    assert verify_lifecycle_document_manifest(manifest,lambda f,d:{**read(f,d),"sha256":"0"*64})["reason"]=="document_content_changed"
    assert verify_lifecycle_document_manifest(manifest,lambda f,d:{**read(f,d),"folder_verified":False})["reason"]=="document_scope_or_version_unverified"
    assert verify_lifecycle_document_manifest(None,read)["reason"]=="canonical_document_manifest_missing"
    assert verify_lifecycle_document_manifest({**manifest,"refs":["library:synthetic-library-id@"+("a"*64)]},
                 read)["reason"]=="library_reference_not_accessible_to_server"
    assert lifecycle_document_manifest({**row,"קישור לתיקיית לקוח":"https://example.test/folders/"+folder},stamp(30),gate) is None


def test_lifecycle_manifest_requires_good_chain_and_exact_row():
    from services.business_events.lifecycle import lifecycle_document_manifest
    row=_canonical_fixture_row(_attest_fixture(fixture()[2:]), **{
        "קישור לתיקיית לקוח":"https://drive.google.com/drive/folders/canonical-folder-id-12345"})
    gate=_canonical_evaluate(row["הערות / מעקב מקור"])
    assert lifecycle_document_manifest(row,stamp(30),gate) is None
    gate=_canonical_evaluate(_attest_fixture(fixture()[1:]))
    assert lifecycle_document_manifest({**row,"_row":858},stamp(30),gate) is None


def _review_folder_fixture():
    from services.business_events.lifecycle import lifecycle_review_target,canonical_lifecycle
    import hashlib
    root="root-fixture-folder-0001"
    spec="spec-fixture-folder-0001"
    quotes="quote-fixture-folder-0001"
    archive="archive-fixture-folder-0001"
    def item(id,name,parent,mime="application/pdf",modified="2026-01-02T00:00:00Z"):
        return {"id":id,"name":name,"parents":[parent],"version":"3",
                "mimeType":mime,"modifiedTime":modified,"trashed":False}
    files={root:[item(spec,"02 מפרטים ושרטוטים",root,"application/vnd.google-apps.folder"),
                 item(quotes,"03 הצעות מחיר",root,"application/vnd.google-apps.folder"),
                 item(archive,"תיקייה היסטורית",root,"application/vnd.google-apps.folder")],
           spec:[item("spec-fixture-document-001","מפרט לאישור.pdf",spec)],
           quotes:[item("quote-fixture-document-001","הצעת מחיר גרסה 1.pdf",quotes),
                   item("quote-fixture-document-002","הצעת מחיר גרסה 2.pdf",quotes,modified="2026-01-03T00:00:00Z")]}
    row=_canonical_fixture_row(**{"קישור לתיקיית לקוח":"https://drive.google.com/drive/folders/"+root,
        "פעולה הבאה":"להמתין לסיום שלד", "תאריך פעולה":"31/01/2027"})
    gate=canonical_lifecycle(row,"canonical-sheet-fixture-id","a"*64,stamp(30),snapshot_complete=True)
    target=lifecycle_review_target(row,gate)
    assert target["recorded_next_action"]=="להמתין לסיום שלד" and target["recorded_followup_date"]=="31/01/2027"
    assert target["folder_id"]==root and target["next_gate"]=="spec_quote"
    all_docs={j["id"]:j for k,v in files.items() for j in v if j["mimeType"]=="application/pdf"}
    listed,read=[],[]
    def listing(parent):
        listed.append(parent)
        return {"files":files[parent]}
    def reader(id,folder,budget):
        assert folder==root and budget<=4*1024*1024
        read.append(id)
        data=("source content "+id).encode()
        return {"status":"read_ok","folder_verified":True,"version":"3","mime":all_docs[id]["mimeType"],
                "bytes":len(data),"content":data,"sha256":hashlib.sha256(data).hexdigest()}
    return row,gate,target,files,listing,reader,listed,read


def test_pre_attestation_review_reads_actual_candidate_bytes_not_stage_or_money():
    from services.business_events.lifecycle import inspect_lifecycle_candidates,owner_lifecycle_view
    row,gate,target,files,listing,reader,listed,read=_review_folder_fixture()
    out=inspect_lifecycle_candidates(target,listing,reader,
            lambda content,mime:{"text_read":True,"text_chars":len(content),"text_partial":False})
    assert out["status"]=="candidate_documents_read" and out["inventory_count"]==3
    assert out["verified_count"]==3 and out["text_read_count"]==3
    assert read==["spec-fixture-document-001","quote-fixture-document-002","quote-fixture-document-001"]
    assert not any("archive" in x for x in listed)
    assert all(x["ref"].startswith("drive:") and x["visual_qa_required"] for x in out["candidate_documents"])
    assert out["source_write"] is False and out["financial_recognition"] is False and out["semantic_qa_verified"] is False
    assert out["business_acceptance"] is False
    ctx={"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"a"*64,
         "lifecycle_by_lead":{LEAD:gate},"lifecycle_review_targets":{LEAD:target}}
    view=owner_lifecycle_view(ctx,LEAD)
    assert view["recorded_next_action"]=="להמתין לסיום שלד"
    assert view["recorded_followup_date"]=="31/01/2027" and view["candidate_stage"] is None
    assert view["next_gate"]=="spec_quote"


def test_pre_attestation_review_rejects_cross_folder_and_changed_version_no_model():
    from services.business_events.lifecycle import inspect_lifecycle_candidates,lifecycle_review_target
    row,gate,target,files,listing,reader,listed,read=_review_folder_fixture()
    bad={**target,"folder_id":"https://untrusted.example"}
    assert inspect_lifecycle_candidates(bad,listing,reader,lambda *_:{})["status"]=="blocked" and not listed
    assert lifecycle_review_target({**row,"_row":999},gate) is None
    foreign=files[target["folder_id"]][0]
    foreign["parents"]=["wrong-parent-fixture-001"]
    out=inspect_lifecycle_candidates(target,listing,reader,lambda *_:{})
    assert out["status"]=="blocked" and not read
    foreign["parents"]=[target["folder_id"]]
    def changed(id,folder,budget):
        return {**reader(id,folder,budget),"version":"4"}
    out=inspect_lifecycle_candidates(target,listing,changed,lambda *_:{"text_read":True})
    assert out["status"]=="candidate_inventory_only" and out["verified_count"]==0
    assert out["source_write"] is False


def test_pre_attestation_document_read_and_partial_folder_coverage():
    from services.business_events.lifecycle import inspect_lifecycle_candidates
    from skills.document_intelligence import read_lifecycle_evidence_text
    _,_,target,files,listing,reader,listed,read=_review_folder_fixture()
    def partial(parent):
        return {**listing(parent),"nextPageToken":"unread"}
    out=inspect_lifecycle_candidates(target,partial,reader,read_lifecycle_evidence_text)
    assert out["listing_partial"] is True and out["text_read_count"]==0 and out["verified_count"]==3
    assert all(x["status"]=="bytes_read" for x in out["candidate_documents"])
    txt=read_lifecycle_evidence_text("מסמך בדיקה".encode(),"application/vnd.google-apps.document")
    assert txt=={"text_read":True,"text_chars":10,"text_partial":False}
    assert read_lifecycle_evidence_text(b"not a file","application/pdf")["text_read"] is False
    assert read_lifecycle_evidence_text(b"test","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")["text_read"] is False


def _stage_review_fixture(note="הערה מקורית"):
    """Distinct specialist/QA receipts and exact source bytes, isolated only."""
    import hashlib,json
    from services.business_events import lifecycle as lc
    row=_canonical_fixture_row(note, **{"קישור לתיקיית לקוח":
                                "https://drive.google.com/drive/folders/canonical-customer-folder-12345"})
    gate=lc.canonical_lifecycle(row,"canonical-sheet-fixture-id","a"*64,stamp(30),snapshot_complete=True)
    target=lc.lifecycle_review_target(row,gate)
    evidence=copy.deepcopy(fixture()[1]["evidence"])
    docs={}
    for k in ("approved_spec_ref","quote_ref","quote_qa_ref"):
        b=evidence[k].encode()
        evidence[k]=_canonical_doc(evidence[k])
        docs[evidence[k][6:].split("@")[0]]=b
    proof=lc.lifecycle_proof(LEAD,857,"spec_quote",stamp(1),evidence)
    digest=lc._hash(proof)
    qid=lc.lifecycle_review_task_id(LEAD,"spec_quote",gate["evidence_hash"])
    sid="11111111-1111-4111-8111-111111111111"
    context={"source_freshness":"verified_same_version","snapshot_sha256":"a"*64,
             "governing_spec":{"health":"read_ok","revision":"test-v1"}}
    common={"source_ref":"ashbelos:owner-console","source_fingerprint":"a"*64,"spec_revision":"test-v1",
            "lead_id":LEAD,"stage":"spec_quote","lifecycle_base_evidence_hash":gate["evidence_hash"]}
    artifact={"role":"independent_chatgpt_qa","outcome":"pass","lead_id":LEAD,"stage":"spec_quote",
              "record_sha256":digest,"reviewed_at":stamp(9),"qa_task_id":qid,"qa_provider_response_id":"resp_test_qa",
              "specialist_task_id":sid,"specialist_provider_response_id":"resp_test_specialist"}
    content=json.dumps(artifact,sort_keys=True,ensure_ascii=False).encode()
    sha=hashlib.sha256(content).hexdigest()
    qref="drive:"+sha[:20]+"@"+sha
    docs[sha[:20]]=content
    specialist={"id":sid,"type":"business_event_ai_specialist","action":"engineering","agent_id":"asif_llm_engineering",
                "status":"done","trace_id":"test-trace","model_used":"fixture-openai","completed_at":stamp(8),
                "input_data":{**common},"output_data":{"task_id":sid,"status":"completed_stage_proposal_only",
                "provider":"openai","model":"fixture-openai","provider_response_id":"resp_test_specialist",
                "record_sha256":digest,"lifecycle_proof":proof}}
    qa={"id":qid,"type":"business_event_ai_qa","action":"auditor","agent_id":"asif_llm_qa",
        "status":"done","trace_id":"test-trace","model_used":"fixture-openai","completed_at":stamp(10),
        "input_data":{**common,"record_sha256":digest},"output_data":{"task_id":qid,"status":"provider_checked",
        "provider":"openai","model":"fixture-openai","provider_response_id":"resp_test_qa","passed":True,
        "specialist_task_id":sid,"record_sha256":digest,"review_ref":qref,"reviewed_at":stamp(9)}}
    def read(file_id,folder,budget,retain=False):
        assert folder==target["folder_id"]
        b=docs[file_id]
        assert len(b)<=budget
        return {"status":"read_ok","folder_verified":True,"version":"1","bytes":len(b),
                "sha256":hashlib.sha256(b).hexdigest(),**({"content":b} if retain else {})}
    return row,gate,target,context,qa,specialist,docs,read


def test_stage_qa_requires_separate_persisted_exact_transition_and_documents():
    from services.business_events import lifecycle as lc
    row,gate,target,context,qa,specialist,docs,read=_stage_review_fixture()
    validate=lambda q,s,c=context:lc.validate_stage_review_tasks(q,s,gate,c,lc._stamp(stamp(30)))
    assert validate(None,specialist)["status"]=="blocked"
    for key,value in (("status","failed"),("agent_id","asif_llm_engineering"),("id","generic-task")):
        assert validate({**qa,key:value},specialist)["status"]=="blocked"
    for key,value in (("provider","other"),("record_sha256","f"*64),("passed",False),
                      ("provider_response_id","resp_test_specialist"),("reviewed_at",stamp(7))):
        assert validate({**qa,"output_data":{**qa["output_data"],key:value}},specialist)["status"]=="blocked"
    assert validate(qa,specialist,{**context,"snapshot_sha256":"c"*64})["status"]=="blocked"
    review=validate(qa,specialist)
    assert review["status"]=="stage_qa_trace_verified"
    checked=lc.verify_stage_review_sources(review,target,read)
    assert checked["status"]=="stage_review_sources_verified" and checked["verified_count"]==4
    assert lc.verify_stage_review_sources(review,{**target,"lead_id":"OTHER"},read)["status"]=="blocked"
    qfile=qa["output_data"]["review_ref"][6:].split("@")[0]
    docs[qfile]=b'{"outcome":"pass"}'
    assert lc.verify_stage_review_sources(review,target,read)["status"]=="blocked"


def test_stage_writer_preserves_entire_row_and_recovers_uncertain_response_without_duplicates():
    from services.business_events import lifecycle as lc
    from services.integrations.lead_writeback import _write_lifecycle_once
    row,gate,target,context,qa,specialist,docs,reader=_stage_review_fixture()
    review=lc.validate_stage_review_tasks(qa,specialist,gate,context,lc._stamp(stamp(30)))
    verified=lc.verify_stage_review_sources(review,target,reader)
    assert verified["status"]=="stage_review_sources_verified"
    values=[""]*44
    for i,key in ((1,"סטטוס"),(7,"שם הלקוח"),(11,"סיכום ומעקב"),(12,"מזהה ליד"),
                  (22,"מצב הצעת מחיר"),(23,"סכום הצעה"),(24,"קישור לתיקיית לקוח"),(25,"הערות / מעקב מקור")):
        values[i]=row[key]
    values[42]="existing unrelated field"
    raw=values[:]
    raw[42]="=FORMULA()"
    original=(values[:],raw[:])
    writes=[]
    def read(): return values[:],raw[:]
    def replace(old,new,expected):
        assert read()==expected and old==values[25]
        writes.append(new)
        values[25]=raw[25]=new
        raise TimeoutError("response lost after write")
    def run(v=verified):return _write_lifecycle_once(read,replace,(857,LEAD,row["שם הלקוח"]),v,
                                                     "canonical-sheet-fixture-id","a"*64,stamp(30))
    assert run({"status":"blocked"})["status"]=="blocked" and not writes
    receipt=run()
    assert receipt["status"]=="verified" and receipt["source_readback_verified"]
    assert receipt["crm_written"] and not receipt["write_response_verified"] and not receipt["financial_recognition"]
    assert values[25].startswith(original[0][25]+"\n"+lc.MARKER)
    assert (values[:25]+values[26:],raw[:25]+raw[26:])==(original[0][:25]+original[0][26:],original[1][:25]+original[1][26:])
    assert run()["replayed"] and len(writes)==1
    values[25]=raw[25]=original[0][25]
    values[23]="changed amount"
    assert run()["status"]=="blocked" and len(writes)==1
