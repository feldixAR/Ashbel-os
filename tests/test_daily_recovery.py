"""Independent database claim tests for same-day recovery. No live transport."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from services.storage.models.scheduler_run import SchedulerRunModel as Claim
from services.storage.models.business_event import BusinessEventModel as Event

ROOT = str(Path(__file__).resolve().parents[1])
WORKER = """
import os, datetime
from scheduler.job_claim import recover_daily_plan_if_due

def work():
    with open(os.environ['RECOVERY_OUTPUT'],'a') as f: f.write('run\\n')
    if os.environ.get('CRASH'): os._exit(17)
    return {'status':'review_required'}

print(recover_daily_plan_if_due(work, lambda: not os.environ.get('NOT_READY'),
         datetime.datetime.fromisoformat(os.environ['AT'])))
"""
SLOT='2027-01-01'
AT='2027-01-01T08:00:00+00:00'


def setup(tmp_path, *, status='blocked', error=None, finished='2027-01-01T05:30:00.500000+00:00', event=False):
    engine=create_engine('sqlite:///'+str(tmp_path/'db.sqlite'))
    Claim.__table__.create(engine)
    Event.__table__.create(engine)
    with Session(engine) as s:
        if status is not None:
            s.add(Claim(job_id='daily_plan',slot=SLOT,status=status,error=error,finished_at=finished))
        if event:
            s.add(Event(id='existing',business_id='ashbel',source='scheduled_management',
                        source_event_id='daily-plan:'+SLOT,event_type='source.snapshot',source_ref='fixture',
                        occurred_at=AT,fingerprint='x'*64,facts={},status='pending'))
        s.commit()
    return engine,{**os.environ,'DATABASE_URL':str(engine.url),'ENVIRONMENT':'test','ENV':'test',
                   'PYTHONPATH':ROOT,'AT':AT,'RECOVERY_OUTPUT':str(tmp_path/'runs')}


def child(env):
    return subprocess.Popen([sys.executable,'-c',WORKER],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)


def finish(proc,expected=0):
    out,err=proc.communicate(timeout=30)
    assert proc.returncode==expected,err
    return out


def runs(tmp_path):
    p=tmp_path/'runs'
    return p.read_text().splitlines() if p.exists() else []


@pytest.mark.parametrize('initial',[None,'blocked'])
def test_same_slot_recovery_has_one_atomic_winner(tmp_path,initial):
    engine,env=setup(tmp_path,status=initial)
    assert 'prerequisite_unavailable' in finish(child({**env,'NOT_READY':'1'}))
    assert not runs(tmp_path)
    workers=[child(env) for _ in range(5)]
    answers=[finish(w) for w in workers]
    assert runs(tmp_path)==['run']
    assert 'review_required' in ''.join(answers)
    assert 'recovery_not_eligible' in finish(child(env))
    with Session(engine) as s:
        row=s.get(Claim,('daily_plan',SLOT))
        assert row.status=='review_required'
        previous=json.loads(row.error)['recovery_from']
        assert previous['status']==('missed' if initial is None else 'blocked')
        if initial:
            assert previous['finished_at']=='2027-01-01T05:30:00.500000+00:00'
            assert previous['reason'].startswith('legacy_governing_spec_unavailable')
        assert s.query(Claim).count()==1


@pytest.mark.parametrize('status,error,finished,event',[
    ('returned',None,'2027-01-01T05:30:00.500000+00:00',False),
    ('failed','RuntimeError','2027-01-01T05:30:00.500000+00:00',False),
    ('claimed',None,None,False),
    ('review_required',None,'2027-01-01T05:30:00.500000+00:00',False),
    ('blocked',None,'2027-01-01T06:30:00+00:00',False),
    ('blocked','unknown','2027-01-01T05:30:00.500000+00:00',False),
    ('blocked','preexecution:governing_spec_unavailable','2027-01-01T06:30:00+00:00',True),
    ('blocked',None,'2027-01-01T05:30:00.500000+00:00',True),
    (None,None,None,True),
])
def test_uncertain_or_existing_event_never_replayed(tmp_path,status,error,finished,event):
    _,env=setup(tmp_path,status=status,error=error,finished=finished,event=event)
    assert 'recovery_not_eligible' in finish(child(env))
    assert not runs(tmp_path)


def test_typed_prerequisite_and_crash_not_replayed(tmp_path):
    engine,env=setup(tmp_path,error='preexecution:governing_spec_unavailable',finished='2027-01-01T06:30:00+00:00')
    finish(child({**env,'CRASH':'1'}),17)
    assert 'recovery_not_eligible' in finish(child(env))
    assert runs(tmp_path)==['run']
    with Session(engine) as s:
        row=s.get(Claim,('daily_plan',SLOT))
        assert row.status=='claimed'
        assert json.loads(row.error)['recovery_from']['reason']=='preexecution:governing_spec_unavailable'


def test_no_recovery_before_daily_time(tmp_path):
    _,env=setup(tmp_path,status=None)
    assert 'outside_recovery_window' in finish(child({**env,'AT':'2027-01-01T05:29:59+00:00'}))
    assert not runs(tmp_path)


def test_aggregate_redacts_arbitrary_text(monkeypatch,caplog):
    from scheduler.job_claim import log_daily_aggregate
    from scheduler import management_review
    monkeypatch.setattr(management_review,'read_daily_management_result',lambda **kwargs:{
        'status':'analyzed','event_id':'11111111-1111-1111-1111-111111111111',
        'research_status':'screened_read_only','research_reason':'private-token-123',
        'qa_passed':True,'verified_new_leads':0,'verified_open_rfqs':0,
        'axes':{'private_homes':{'status':'structured_source_scanned','reason':'private-person','candidate_count':25}},
        'candidates':[{'revenue_axis':'private_homes','ready_for_approval':True,'name':'PRIVATE'}]})
    log_daily_aggregate(SLOT)
    payload=json.loads(caplog.records[-1].message.split('daily_business_aggregate ')[1])
    assert payload['axes']['private_homes']['candidate_count']==25
    assert payload['axes']['private_homes']['ready_count']==1
    assert payload['research_reason']=='unclassified'
    assert 'private-token' not in caplog.text and 'PRIVATE' not in caplog.text


def test_aggregate_reports_historical_exact_guard_and_redacted_axis_progress(monkeypatch, caplog):
    from scheduler.job_claim import log_daily_aggregate
    from scheduler import management_review
    from services.business_events import openai_pilot
    from types import SimpleNamespace
    rows=[SimpleNamespace(action="research",output_data={"guard_micro_usd":850_000,"settled":False})]*5
    guard = openai_pilot._ledger_summary(rows)
    guard["private_provider_token"]="DO_NOT_LOG"
    guard["research_admission_blockers"].append("private-denial")
    guard["actual_billing_verified"]=True
    monkeypatch.setattr(management_review,'read_daily_management_result',lambda **kwargs:{
        'status':'analyzed','event_id':'11111111-1111-1111-1111-111111111111',
        'research_status':'blocked','research_reason':'openai_pilot_lifetime_limit',
        'pilot_guard_before_research':guard,
        'qa_passed':True,
        'axes':{'private_homes':{'status':'direct_scan_partial_no_qualified','reason':'openai_pilot_lifetime_limit',
             'candidate_count':None,'direct_attempt_count':2,'remaining_url_count':7,'direct_scan_partial':True,
             'receipt_reused':False,'observed_tool_calls':0,'url':'private-url'},
             'residential_buildings':{'direct_attempt_count':False,'remaining_url_count':'private-number',
                  'observed_tool_calls':-1}}})
    log_daily_aggregate(SLOT,project_event_id='11111111-1111-1111-1111-111111111111')
    payload=json.loads(caplog.records[-1].message.split('project_business_aggregate ')[1])
    saved=payload['pilot_guard_before_research']
    assert saved['research_admission_blockers']==['guarded_amount_limit']
    assert saved['guarded_micro_usd']==4_250_000 and saved['remaining_guard_micro_usd']==500_000
    assert saved['research_reservations']==5 and saved['remaining_research_reservations']==35
    assert saved['actual_billing_verified'] is False
    assert payload['axes']['private_homes']['remaining_url_count']==7
    assert payload['axes']['private_homes']['direct_attempt_count']==2
    assert payload['axes']['private_homes']['observed_tool_calls']==0
    assert payload['axes']['residential_buildings']['direct_attempt_count'] is None
    assert payload['axes']['residential_buildings']['remaining_url_count'] is None
    assert payload['axes']['residential_buildings']['observed_tool_calls'] is None
    assert not any(secret in caplog.text for secret in ('DO_NOT_LOG','private-denial','private-url','private-number'))
