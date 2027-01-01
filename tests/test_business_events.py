"""Real persistent inbox/agent execution; synthetic business records only."""
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch
import pytest

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('ENV', 'test')
from services.business_events import runtime as rt
from services.storage.db import create_all_tables, engine, get_session
from services.storage.models.business_event import BusinessEventModel
from services.storage.models.task import TaskModel


@pytest.fixture(autouse=True)
def database(monkeypatch):
    if engine.url.get_backend_name() != 'sqlite' or engine.url.database != ':memory:':
        pytest.fail('Business event tests require an isolated in-memory SQLite database.')
    monkeypatch.setenv('BUSINESS_ID', 'ashbel')
    monkeypatch.setenv('ASHBEL_BUSINESS_EVENTS_ENABLED', 'true')
    create_all_tables()
    with get_session() as s:
        s.query(BusinessEventModel).delete()
        s.query(TaskModel).filter_by(type='business_event_department').delete()


def envelope(key='synthetic-1'):
    return dict(source='synthetic_public_source', source_event_id=key, event_type='opportunity.discovered',
                occurred_at='2026-11-16T10:00:00+00:00', source_ref='https://example.invalid/public-project',
                facts={'contact_permission': 'unverified', 'project_stage': 'not_verified'})


def context():
    return dict(health='read_ok', snapshot_sha256='synthetic-context-sha',
                capacity_state='unknown', lead_count=1, work_count=1, decisions=[
                    {'code':'supplier_capacity_unknown', 'instruction':'לאמת קיבולת לפני הרחבת פניות.'}],
                actions=[{'subject':'ספק סינתטי','kind':'supplier','action':'בדיקת ייצור',
                          'disposition':'actionable','blocked_reasons':[],'due_date':None,
                          'evidence':{'range':"'תור עבודה'!A2:H2"}}], source_ranges=["'תור עבודה'!A1:H50"])


def test_idempotency_conflict_and_business_isolation():
    first = rt.ingest_event(envelope())
    assert rt.ingest_event(envelope())['duplicate'] is True
    duplicate = envelope(); duplicate['occurred_at'] = '2026-11-16T12:00:00+00:00'
    assert rt.ingest_event(duplicate)['id'] == first['id']
    changed = envelope();changed['facts']['project_stage'] = 'different'
    with pytest.raises(ValueError, match='source_event_conflict'):
        rt.ingest_event(changed)
    changed = envelope('other');changed['business_id'] = 'other-business'
    with pytest.raises(ValueError, match='wrong_business'):
        rt.ingest_event(changed)
    with patch.dict(os.environ, {'BUSINESS_ID':'other-business'}):
        assert rt.get_event(first['id']) is None


def test_actual_department_execution_preserves_evidence_and_outbound_boundary():
    event = rt.ingest_event(envelope())
    result = rt.process_event(event['id'], context=context())
    assert result['status'] == 'analyzed'
    stored = rt.get_event(event['id'])
    out = stored['output']
    assert out['external_execution'] is False
    assert out['independent_auditor']['passed'] is True
    assert out['departments']['sales']['status'] == 'missing_data'
    assert out['departments']['finance']['financial_truth']['collected_ils'] is None
    assert out['ceo_decision']['code'] == 'qualify_supplier'
    assert out['source_writeback']['status'] == 'not_attempted'
    with get_session() as s:
        tasks = s.query(TaskModel).filter_by(trace_id=result['trace_id']).all()
        assert len(tasks) == len(out['departments']) + 1
        assert all(t.status=='done' and t.model_used=='native_deterministic' for t in tasks)
        assert all('context' not in t.input_data and 'event_id' in t.input_data for t in tasks)
    assert rt.process_event(event['id'], context=context())['status'] == 'not_claimed'


@pytest.mark.parametrize('match_count', (0, 1, 2))
def test_customer_update_uses_only_an_unambiguous_existing_work_item(match_count):
    source = context()
    item = {'subject': 'לקוח סינתטי', 'kind': 'customer', 'disposition': 'future',
            'action': 'מעקב פנימי', 'due_date': '2026-11-19', 'blocked_reasons': [],
            'evidence': {'range': "'תור עבודה'!A3:H3"}}
    source['actions'].extend(item.copy() for _ in range(match_count))
    event = envelope()
    event.update(event_type='customer.updated', facts={'work_item_subject': item['subject']})
    event_id = rt.ingest_event(event)['id']
    assert rt.process_event(event_id, context=source)['status'] == 'analyzed'
    output = rt.get_event(event_id)['output']
    decision = output['ceo_decision']
    assert decision['executed_external_action'] is False
    assert decision['next_action']['execution'] == 'internal_review_only'
    assert output['source_writeback']['status'] == 'not_attempted'
    if match_count == 1:
        assert decision['code'] == 'review_customer_work_item'
        assert decision['next_action']['work_item'] == item
    else:
        assert decision['code'] == 'resolve_customer_work_item'
        assert 'work_item' not in decision['next_action']


@pytest.mark.parametrize('event_type', ('customer.updated', 'quote.received', 'supplier.updated', 'console'))
def test_existing_event_pipeline_writes_and_reads_one_note(event_type, monkeypatch):
    from services.integrations import business_source
    from services.integrations.business_source import WORK_HEADERS, WORK_SECTION_END

    source = context()
    kind = 'supplier' if event_type == 'supplier.updated' else 'customer'
    source['spreadsheet_id'] = 'authorized_workbook_0001'
    source['actions'].append({
        'subject': kind, 'kind': kind, 'disposition': 'future',
        'action': 'internal follow-up', 'due_date': '2026-11-19', 'blocked_reasons': [],
        'evidence': {'range': "'תור עבודה'!A3:H3"},
    })
    rows = [list(WORK_HEADERS), [], [kind, 'next', 'date', 'open', 'owner', 'old note'],
            [WORK_SECTION_END]]
    event = envelope()
    event.update(event_type=event_type, facts={'work_item_subject': kind})
    if kind == 'supplier':
        event['facts']['prices_ils_ex_vat'] = {
            'manufacturing_oral': 20000, 'opening': 23000, 'manufacturing_estimate': 25000,
            'installation_low': 3000, 'installation_high': 4000, 'scenario_sale': 32000,
            'market_quote': 33000, 'market_floor': 31000,
        }
    monkeypatch.setenv('ASHBEL_CRM_WRITEBACK_ENABLED', 'true')
    monkeypatch.setenv('ASHBEL_CRM_WRITEBACK_SOURCE', event['source'])
    monkeypatch.setenv('ASHBEL_SOURCE_SPREADSHEET_ID', source['spreadsheet_id'])
    monkeypatch.setenv('ASHBEL_CRM_WORK_SHEET_ID', '12')
    monkeypatch.setenv('ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON', json.dumps(
        {'type': 'service_account', 'token_uri': 'https://oauth2.googleapis.com/token'}))

    def get(url, **kwargs):
        payload = ({'values': rows} if '/values/' in url else
                   {'sheets': [{'properties': {'title': 'תור עבודה', 'sheetId': 12}}]})
        return Mock(json=Mock(return_value=payload))

    def post(url, *, json, **kwargs):
        request = json['requests'][0]['findReplace']
        assert request['find'] == rows[2][5]
        assert request['range']['startRowIndex'] == 2 and request['range']['startColumnIndex'] == 5
        rows[2][5] = request['replacement']
        return Mock(json=Mock(return_value={'replies': [{'findReplace': {'occurrencesChanged': 1}}]}))

    with patch('google.oauth2.service_account.Credentials.from_service_account_info'), \
         patch('google.auth.transport.requests.AuthorizedSession') as transport:
        session = transport.return_value.__enter__.return_value
        session.get.side_effect = get
        session.post.side_effect = post
        if event_type == 'console':
            from flask import Flask
            from api.routes.commands import bp

            app = Flask(__name__)
            app.register_blueprint(bp, url_prefix='/api')
            client = app.test_client()
            monkeypatch.setenv('OS_API_KEY', 'test-console')
            monkeypatch.setattr(business_source, 'load_business_context', lambda: source)
            headers = {'X-API-Key': 'test-console'}
            url = '/api/command'
            message = {'command': 'עדכון customer: קיבלנו מפרט לבדיקה.', 'mode': 'business_update'}
            assert client.post(url, json=message).status_code == 401
            ambiguous = dict(message, command='יש עדכון עבור customer, ספק סינתטי.')
            assert client.post(url, json=ambiguous, headers=headers).status_code == 422
            assert not rt.recent_events() and session.post.call_count == 0
            response = client.post(url, json=message, headers=headers)
            assert response.status_code == 200
            data = response.get_json()['data']
            assert "מנכ״ל AshbelOS" in data['message'] and data['crm_cell'] == "'תור עבודה'!F3"
            record = rt.get_event(data['event_id'])
            assert record['trace_id'] == data['trace_id']
            assert record['output']['independent_auditor']['passed'] is True
            assert record['output']['departments'] and not record['output']['external_execution']
            assert rows[2][5].count(message['command']) == 1 and 'החלטת מנכ״ל' in rows[2][5]
            again = client.post(url, json=message, headers=headers).get_json()['data']
            assert again['event_id'] == data['event_id'] and again['duplicate'] is True
            session.post.assert_called_once()
            followup = dict(message, command='בנוסף, הגיעו הערות למהנדס.', previous_event_id=data['event_id'])
            assert client.post(url, json=dict(followup, previous_event_id=None), headers=headers).status_code == 422
            result = client.post(url, json=followup, headers=headers)
            assert result.status_code == 200
            continuation = rt.get_event(result.get_json()['data']['event_id'])
            assert continuation['facts']['work_item_subject'] == record['facts']['work_item_subject']
            assert continuation['facts']['owner_update'] == followup['command']
            assert rows[2][5].count(followup['command']) == 1
            unclear = dict(message, command='ההצעה תגיע ביום חמישי.')
            assert client.post(url, json=unclear, headers=headers).status_code == 422
            clarification = dict(message, command='customer', pending_message=unclear['command'])
            result = client.post(url, json=clarification, headers=headers)
            assert result.status_code == 200
            clarified = rt.get_event(result.get_json()['data']['event_id'])
            assert clarified['facts']['owner_update'] == unclear['command']
            assert rows[2][5].count(unclear['command']) == 1
            assert session.post.call_count == 3

            view = dict(message, command='תן לי תמונת מצב של העסק')
            overview = client.post(url, json=view, headers=headers).get_json()['data']
            assert overview['intent'] == 'business_review' and overview['context_event_id'] is None
            record = rt.get_event(overview['event_id'])
            assert record['output']['source_writeback']['status'] == 'not_attempted'
            assert record['output']['independent_auditor']['passed'] is True
            assert record['output']['ceo_decision']['work_counts']['future'] == 1
            assert '2 פתוחים' in overview['message'] and 'טרם אומתו' in overview['message']
            replay = client.post(url, json=view, headers=headers).get_json()['data']
            assert replay['duplicate'] is True and replay['trace_id'] == overview['trace_id']
            priorities = dict(message, command='איזה עסקאות כדאי לקדם היום?')
            result = client.post(url, json=priorities, headers=headers).get_json()['data']
            assert result['event_id'] != overview['event_id']
            assert 'עסקאות לקידום' in result['message'] and 'אין עסקה עם צעד זמין' in result['message']
            deal = dict(message, command='איך לקדם את customer?')
            review = client.post(url, json=deal, headers=headers).get_json()['data']
            assert review['intent'] == 'business_review' and review['context_event_id'] == review['event_id']
            assert 'מועד המעקב' in review['message'] and 'internal follow-up' in review['message']
            next_step = dict(message, command='ומה הצעד הבא?', previous_event_id=review['context_event_id'])
            assert client.post(url, json=next_step, headers=headers).get_json()['data']['event_id'] == review['event_id']
            denied = dict(message, command='תשלח הודעה ללקוח customer')
            assert client.post(url, json=denied, headers=headers).status_code == 403
            assert session.post.call_count == 3
            return

        first = rt.ingest_event(event)
        result = rt.process_event(first['id'], context=source)
        audit = rt.get_event(first['id'])['output']
        assert result['status'] == 'analyzed' and audit['independent_auditor']['passed']
        assert audit['source_writeback'] == {'status': 'verified', 'replayed': False, 'cell': "'תור עבודה'!F3"}
        assert 'marketing' in audit['not_run_roles'] and audit['external_execution'] is False
        assert rt.ingest_event(event)['duplicate']
        assert rt.process_event(first['id'], context=source)['status'] == 'not_claimed'
        session.post.assert_called_once()
        assert session.get.call_count == 3
        assert rows[2][:5] == [kind, 'next', 'date', 'open', 'owner']
        if kind == 'supplier':
            assert {'sales', 'pricing', 'operations', 'procurement', 'engineering', 'finance'} <= audit['departments'].keys()
            review = audit['ceo_decision']['supplier_review']
            assert review['disposition'] == 'hold_commitment'
            assert review['manufacturing']['estimate_gap_pct'] == 20
            assert review['scenario']['gap_before_other_costs'] == [8000, 9000]
            assert all(value in rows[2][5] for value in ('20,000', '3,000–4,000', '8,000–9,000', '0.800'))


def test_missing_source_blocks_without_consuming_attempts_and_retry_preserves_event():
    eid = rt.ingest_event(envelope())['id']
    clock = dt.datetime.now(dt.timezone.utc)
    assert rt.process_event(eid, context={'health':'unavailable'}, clock=clock)['status']=='blocked'
    assert rt.get_event(eid)['attempts'] == 0
    assert rt.process_event(eid, context=context(), clock=clock+dt.timedelta(minutes=16))['status']=='analyzed'


def test_role_failure_redacted_retries_then_dead_letter():
    eid = rt.ingest_event(envelope())['id']
    clock = dt.datetime.now(dt.timezone.utc)
    with patch.object(rt, '_run_role', side_effect=RuntimeError('SECRET customer data')):
        for i in range(3):
            result = rt.process_event(eid, context=context(), clock=clock+dt.timedelta(minutes=20*i))
    assert result['status']=='dead_letter'
    stored = rt.get_event(eid)
    assert stored['attempts']==3 and stored['last_error_code']=='RuntimeError'
    assert 'SECRET' not in json.dumps(stored)


def test_restart_reclaims_expired_pure_analysis_and_rejects_stale_commit():
    eid = rt.ingest_event(envelope())['id']
    clock = dt.datetime.now(dt.timezone.utc)
    token = rt._claim(eid, clock)
    assert token
    assert rt.process_event(eid, context=context(), clock=clock)['status']=='not_claimed'
    assert rt.process_event(eid, context=context(), clock=clock+dt.timedelta(minutes=6))['status']=='analyzed'
    assert rt._finish(eid, token, status='analyzed', output={'stale':True}) is False
    assert 'stale' not in rt.get_event(eid)['output']


def test_auditor_is_independent_and_rejects_unsafe_ceo_decision():
    from services.business_events.departments import DepartmentExpert
    eid = rt.ingest_event(envelope())['id']
    verdict = DepartmentExpert('auditor').analyze(rt.get_event(eid), context(), {
        'departments':{'finance':{'mode':'native_deterministic','evidence':{'source_ref':'fixture'}}},
        'ceo_decision':{'code':'expand_outreach','executed_external_action':True,'collected_ils':100},
    })
    assert verdict['passed'] is False
    assert set(verdict['violations'])=={'capacity_gate_bypassed','external_execution_not_proven','unproven_collection'}


def test_snapshot_repeat_has_no_duplicate_even_with_different_fetch_time():
    c=context();c.update(spreadsheet_id='synthetic',fetched_at='2026-11-16T10:00:00+00:00')
    first=rt.enqueue_source_snapshot(c)
    c['fetched_at']='2026-11-16T12:00:00+00:00'
    assert rt.enqueue_source_snapshot(c)['id']==first['id']


def test_intake_auth_and_bounded_validation(monkeypatch):
    monkeypatch.setenv('OS_API_KEY','synthetic-key')
    from api.app import create_app
    with patch('scheduler.revenue_scheduler.start'):
        client=create_app().test_client()
    assert client.post('/api/business_events/ingest',json=envelope()).status_code==401
    headers={'X-API-Key':'synthetic-key'}
    assert client.post('/api/business_events/ingest',json=envelope(),headers=headers).status_code==201
    assert client.post('/api/business_events/ingest',json=envelope(),headers=headers).status_code==200
    bad=envelope('bad');bad['occurred_at']='2026-11-16'
    assert client.post('/api/business_events/ingest',json=bad,headers=headers).status_code==400
    monkeypatch.setenv('ASHBEL_BUSINESS_EVENTS_ENABLED','false')
    assert client.get('/api/business_events',headers=headers).status_code==503


def test_adapter_snapshot_routes_to_real_experts():
    from services.integrations.business_source import interpret_snapshot,WORK_HEADERS,LEAD_HEADERS
    payload={'valueRanges':[{'values':[list(LEAD_HEADERS),['דוגמה','s-1','חדש','בדיקה','']]},
             {'values':[list(WORK_HEADERS),['ספק סינתטי','הכשרת ספק','2026-11-16','טרם הוכשרה חלופה','בעלים','','fixture','תפעול'],
                        ['מעקבי לידים']]}]}
    c=interpret_snapshot(payload,'synthetic-sheet-id','2026-11-16T12:00:00+00:00')
    eid=rt.enqueue_source_snapshot(c)['id']
    assert rt.process_event(eid,context=c)['status']=='analyzed'
    assert rt.get_event(eid)['output']['departments']['procurement']['actions'][0]['code']=='qualify_supplier'


def test_multi_process_claims_are_exclusive(tmp_path):
    # Independent engines/processes share a file, as Gunicorn workers do. No
    # global threading lock or mocked session can satisfy this test.
    db=tmp_path/'shared.sqlite'
    base=Path(__file__).resolve().parents[1]
    env={**os.environ,'DATABASE_URL':f'sqlite:///{db}','PYTHONPATH':str(base),'ENV':'test','ENVIRONMENT':'test'}
    setup="""from services.storage.db import create_all_tables
from services.business_events.runtime import ingest_event
create_all_tables()
print(ingest_event(%r)['id'])
""" % envelope()
    eid=subprocess.check_output([sys.executable,'-c',setup],env=env,text=True).strip().splitlines()[-1]
    script="""from services.business_events.runtime import _claim,now
print('won' if _claim(%r,now()) else 'lost')
""" % eid
    workers=[subprocess.Popen([sys.executable,'-c',script],env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(6)]
    outputs=[p.communicate(timeout=30)[0].strip().splitlines()[-1] for p in workers]
    assert outputs.count('won')==1 and outputs.count('lost')==5


def test_existing_followup_job_uses_governed_inbox_not_legacy_sender():
    from scheduler.revenue_scheduler import _job_followup
    with patch('services.business_events.runtime.poll_source_and_process', return_value={'results':[]}) as poll, \
         patch('engines.outreach_engine.outreach_engine.run_followup_batch', side_effect=AssertionError('legacy send')):
        assert _job_followup()=={'results':[]}
        poll.assert_called_once()


def test_expired_final_lease_becomes_dead_letter():
    eid=rt.ingest_event(envelope())['id']
    clock=dt.datetime.now(dt.timezone.utc)
    with get_session() as s:
        row=s.get(BusinessEventModel,eid)
        row.status='processing';row.attempts=rt.MAX_ATTEMPTS
        row.lease_until=(clock-dt.timedelta(minutes=1)).isoformat();row.lease_token='crashed'
    rt.process_pending(context=context())
    assert rt.get_event(eid)['status']=='dead_letter'


def test_storage_unavailable_never_invokes_department():
    with patch('services.business_events.runtime.get_session', side_effect=RuntimeError('unavailable')), \
         patch('services.business_events.runtime._run_role') as role:
        with pytest.raises(RuntimeError):
            rt.process_event('synthetic',context=context())
        role.assert_not_called()


def test_inbound_reply_gets_specific_ceo_action_without_automatic_response():
    e=envelope();e['event_type']='message.received'
    eid=rt.ingest_event(e)['id']
    rt.process_event(eid,context=context())
    out=rt.get_event(eid)['output']
    assert out['ceo_decision']['code']=='review_inbound'
    assert out['ceo_decision']['requires_owner_approval'] is True
    assert out['external_execution'] is False and out['independent_auditor']['passed'] is True


def test_healthy_processing_leases_do_not_starve_pending_batch():
    old=rt.ingest_event(envelope('old'))['id']
    assert rt._claim(old,dt.datetime.now(dt.timezone.utc))
    new=rt.ingest_event(envelope('new'))['id']
    results=rt.process_pending(limit=1,context=context())
    assert len(results)==1 and results[0]['id']==new and results[0]['status']=='analyzed'


def test_supplier_event_resolves_existing_procurement_work_item_only(monkeypatch):
    from services.business_events.runtime import ingest_event, process_event, get_event
    from services.integrations import crm_writeback
    monkeypatch.setenv('ASHBEL_CRM_WRITEBACK_ENABLED', 'true')
    monkeypatch.setattr(crm_writeback, 'write_review_note', lambda event, context, decision: {'status': 'verified', 'replayed': False, 'cell': "'תור עבודה'!F16"} if decision.get('code') == 'review_supplier_work_item' else {'status': 'blocked', 'reason': 'wrong_target'})
    context_data = context()
    context_data['actions'] = [{'subject': 'פיילוט קבלן ראשי — רכש ייצור + צוות התקנה', 'kind': 'supplier', 'action': 'השוואה', 'disposition': 'actionable', 'blocked_reasons': [], 'due_date': None, 'evidence': {'range': "'תור עבודה'!A16:H16"}}]
    event = envelope('meeting-imad-yosef-20261118')
    event.update(event_type='supplier.updated', source='owner_internal', source_ref='existing_crm_work_item_16', facts={'work_item_subject': 'פיילוט קבלן ראשי — רכש ייצור + צוות התקנה', 'supplier_meeting': '18.11.2026', 'external_contact_authorized': False})
    e = ingest_event(event)
    assert process_event(e['id'], context=context_data)['status'] == 'analyzed'
    out = get_event(e['id'])['output']
    assert out['ceo_decision']['code'] == 'review_supplier_work_item'
    assert out['source_writeback']['status'] == 'verified'
    assert out['independent_auditor']['passed'] is True
    assert out['external_execution'] is False
    assert len(out['departments']) >= 6
    assert ingest_event(event)['duplicate'] is True
    assert process_event(e['id'], context=context_data)['status'] == 'not_claimed'


def test_owner_discovers_crm_candidates_without_using_call_queue_or_writing(monkeypatch):
    from flask import Flask
    from api.routes import owner_chat
    from services.business_events import openai_responses

    source = context()
    base = dict(name="מועמד לדוגמה", area="מרכז", city="רעננה", stage="שלד",
                work_type="חלונות", relevance="חם", range="'לידים'!A2:AE2")
    source["prospect_records"] = [
        dict(base, id="existing-1", status="חדש"),
        dict(base, id="existing-2", status="לא רלוונטי", range="'לידים'!A3:AE3"),
    ]
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: source)
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    model = Mock(side_effect=['{"intent":"calls"}', '{"intent":"prospecting","areas":["רעננה"]}'])
    monkeypatch.setattr(openai_responses, "invoke_owner", model)
    with Flask(__name__).app_context():
        calls, _ = owner_chat.respond("איזה טלפונים כבר ממתינים לי בתור?", {})
        leads, status = owner_chat.respond("תוציא מהמאגר כמה הזדמנויות לחלונות ברעננה", {})
    calls, leads = (response.get_json()["data"] for response in (calls, leads))
    assert "חיוג" in calls["message"]
    assert status == 200 and leads["intent"] == "business_prospecting"
    assert "סיננתי 2" in leads["message"] and "נמצאו 1" in leads["message"]
    assert "מועמד לדוגמה" in leads["message"]
    assert "איתור מחוץ ל־CRM דורש מקור חיפוש מחובר" in leads["message"]
    output = rt.get_event(leads["event_id"])["output"]
    assert output["independent_auditor"]["passed"]
    assert output["external_execution"] is False
    assert output["source_writeback"]["status"] == "not_attempted"
    assert sorted(output["departments"]) == ["knowledge", "marketing", "sales"]
    assert model.call_count == 2


def test_daily_management_review_uses_durable_event_and_no_owner_spoof(monkeypatch):
    from scheduler.management_review import run_management_review
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-15T07:30:00+02:00",
                  governing_spec={"health": "read_ok", "revision": "v1"},
                  source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    result = run_management_review(source)
    assert result["status"] == "review_required"
    assert result["writeback_status"] == "not_attempted"
    stored = rt.get_event(result["event_id"])
    assert stored["source"] == "scheduled_management"
    assert stored["source_ref"] == "synthetic"
    assert stored["output"]["independent_auditor"]["passed"]
    assert stored["output"]["ai_specialists"]["status"] == "not_applicable"
    assert stored["output"]["ai_specialists"]["reason"] == "subscription_review_no_exact_phase1_packet"
    assert set(stored["output"]["departments"]) == {
        "sales", "finance", "pmo", "knowledge", "engineering",
        "procurement", "pricing", "operations", "strategy"}
    with get_session() as session:
        count = session.query(TaskModel).filter_by(trace_id=result["trace_id"]).count()
    replay = run_management_review(source)
    assert replay["duplicate"]
    assert replay["event_id"] == result["event_id"]
    assert replay["trace_id"] == result["trace_id"]
    with get_session() as session:
        assert session.query(TaskModel).filter_by(trace_id=result["trace_id"]).count() == count
    source["fetched_at"] = "2026-12-16T07:30:00+02:00"
    following = run_management_review(source)
    assert following["event_id"] != result["event_id"]
    assert following["source_comparison"]["previous_event_id"] == result["event_id"]
    assert following["source_comparison"]["changed_tabs"] == []


def test_quote_event_runs_full_commercial_chain_and_no_fake_margin(monkeypatch):
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    event = envelope("quote-chain")
    event.update(event_type="quote.received", facts={"work_item_subject": "synthetic deal"})
    eid = rt.ingest_event(event)["id"]
    receipt = rt.process_event(eid, context=context())
    out = rt.get_event(eid)["output"]
    assert receipt["status"] == "analyzed"
    assert set(out["departments"]) == {"sales", "engineering", "procurement", "pricing",
                                         "operations", "finance", "strategy", "pmo", "knowledge"}
    assert out["departments"]["pricing"]["status"] == "missing_data"
    assert out["departments"]["finance"]["financial_truth"] == {
        "collected_ils": None, "verified_contractor_profit_ils": None}
    assert out["independent_auditor"]["passed"] and not out["external_execution"]
    assert out["source_writeback"]["status"] == "not_attempted"
    with get_session() as s:
        tasks = s.query(TaskModel).filter_by(trace_id=receipt["trace_id"]).all()
        assert {t.action for t in tasks} == {*out["departments"], "auditor"}
    assert rt.process_event(eid, context=context())["status"] == "not_claimed"


def test_13_week_cashflow_preserves_intraweek_shortfall_and_never_claims_actual_profit(monkeypatch):
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    flows = [("2026-12-16", 20000), ("2026-12-17", -16000),
             ("2026-12-23", 16000), ("2026-12-24", -11140),
             ("2026-12-30", -5900), ("2027-01-06", 11200),
             ("2027-01-07", -2360), ("2027-01-20", -1800)]
    results = []
    for label, date_of_advance in [("covered", "2026-12-16"), ("delayed", "2026-12-18")]:
        event = envelope(label)
        event.update(event_type="supplier.updated", facts={"cashflow_scenario": {
            "start_date": "2026-12-15", "opening_balance_agorot": 0,
            "reserve_agorot": 200000,
            "flows": [{"date": date_of_advance if i == 0 else day, "amount_agorot": amount * 100}
                      for i, (day, amount) in enumerate(flows)]}})
        eid = rt.ingest_event(event)["id"]
        assert rt.process_event(eid, context=context())["status"] == "analyzed"
        out = rt.get_event(eid)["output"]
        result = out["departments"]["finance"]["cashflow_scenario_gate"]
        results.append(result)
        assert out["ceo_decision"]["cashflow_scenario_gate"] == result
        assert out["ceo_decision"]["cashflow_commitment"] == "hold_until_verified_cashflow"
        assert out["departments"]["finance"]["financial_truth"]["collected_ils"] is None
        assert out["independent_auditor"]["passed"] and not out["external_execution"]
    good, bad = results
    assert good["status"] == "covered_in_scenario"
    assert bad["status"] == "blocked_funding_gap"
    assert bad["first_shortfall_date"] == "2026-12-17"
    assert bad["minimum_balance_agorot"] == -1600000
    assert good["weekly_closing_agorot"] == bad["weekly_closing_agorot"]
    assert len(good["weekly_closing_agorot"]) == 13
    assert good["closing_balance_agorot"] == 1000000
    assert not good["verified_forecast"] and not bad["verified_forecast"]


def test_cashflow_requires_complete_bounded_data_and_does_not_assume_same_day_receipt():
    from services.business_events.departments import cashflow_scenario
    assert cashflow_scenario({})["status"] == "invalid_or_incomplete"
    same_day = {"start_date": "2026-12-15", "opening_balance_agorot": 0,
                "reserve_agorot": 0, "flows": [
                    {"date": "2026-12-16", "amount_agorot": 100},
                    {"date": "2026-12-16", "amount_agorot": -100}]}
    assert cashflow_scenario(same_day)["status"] == "blocked_funding_gap"


def test_management_full_role_coverage_with_hot_return_supplier_and_marketing_hold(monkeypatch):
    from scheduler.management_review import run_management_review
    from services.business_events.departments import ROLES
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-15T07:30:00+02:00",
                  governing_spec={"health": "read_ok", "revision": "v1"},
                  source_freshness="verified_same_version", source_version="10",
                  marketing_paused=True,
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    source["actions"].append({"subject": "synthetic hot return", "kind": "customer",
        "action": "internal return review", "disposition": "actionable",
        "blocked_reasons": [], "due_date": "2026-12-14",
        "evidence": {"range": "'תור עבודה'!A3:H3"}})
    result = run_management_review(source)
    out = rt.get_event(result["event_id"])["output"]
    assert result["status"] == "review_required"  # no verified business execution
    assert set(out["departments"]) == set(ROLES) - {"auditor"}
    assert out["not_run_roles"] == []
    assert out["departments"]["marketing"]["missing"] == ["marketing_release"]
    assert out["ceo_decision"]["priority_items"][0]["subject"] == "synthetic hot return"
    assert out["independent_auditor"]["passed"]
    assert out["ai_specialists"]["status"] == "not_applicable" and not out["external_execution"]
    assert out["ai_specialists"]["reason"] == "subscription_review_no_exact_phase1_packet"
    with get_session() as s:
        tasks = s.query(TaskModel).filter_by(trace_id=result["trace_id"]).all()
        assert {t.action for t in tasks} == set(ROLES)
        assert all(t.model_used == "native_deterministic" for t in tasks)
    from services.business_events.departments import DepartmentExpert
    stored = rt.get_event(result["event_id"])
    incomplete = {r: v for r, v in out["departments"].items() if r != "procurement"}
    audit = DepartmentExpert("auditor").analyze(stored, source, {
        "departments": incomplete, "ceo_decision": out["ceo_decision"]})
    assert not audit["passed"]
    assert "management_role_coverage_mismatch" in audit["violations"]


def test_scheduled_management_event_rejects_stale_policy():
    source = context()
    source.update(spreadsheet_id="synthetic", governing_spec={"health": "read_ok", "revision": "v2"})
    event = rt.ingest_event({
        "source": "scheduled_management", "source_event_id": "daily-plan:2026-12-15",
        "source_ref": "synthetic", "event_type": "source.snapshot",
        "occurred_at": "2026-12-15T07:30:00+02:00",
        "facts": {"snapshot_sha256": source["snapshot_sha256"], "spec_revision": "v1"},
    })
    result = rt.process_event(event["id"], context=source)
    assert result["status"] == "review_required"
    stored = rt.get_event(event["id"])
    assert stored["last_error_code"] == "management_source_version_mismatch"
    assert not stored["trace_id"]

def test_existing_poll_consumes_explicit_project_review_once_with_persisted_roles(monkeypatch):
    """Use the real durable inbox, role executor and audit; no live Sheets/model calls."""
    from scheduler.management_review import PROJECT_SUBJECT
    from services.integrations import business_source, governing_spec, crm_writeback
    rid = "a" * 32
    monkeypatch.delenv("ASHBEL_PROJECT_REVIEW_AI_REQUEST_ID", raising=False)
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED", "true")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-15T07:30:00+02:00",
                  source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")},
                  lead_review={"identified_records": 1, "active_unclosed_records": 1,
                               "missing_next_action": 0, "missing_followup_date": 0,
                               "dated_due_today": 0, "dated_overdue": 0})
    source["actions"].append({"subject": PROJECT_SUBJECT, "kind": "internal",
        "action": f"review\n[ashbel-project-review:{rid}]", "disposition": "actionable",
        "blocked_reasons": [], "due_date": None, "evidence": {"range": "'תור עבודה'!A13:H13",
        "note_sha256": "b" * 64}})
    monkeypatch.setattr(business_source, "load_business_context", lambda: source)
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {"health": "read_ok", "revision": "v1"})
    writes = []
    def fake_managed_write(event, ctx, decision):
        if event["facts"].get("project_request_id") != rid:
            return {"status": "not_attempted"}
        writes.append(decision["management_reconciliation"])
        return {"status": "verified", "cell": "'תור עבודה'!F13"}
    monkeypatch.setattr(crm_writeback, "write_review_note", fake_managed_write)
    outcome = rt.poll_source_and_process()["project_review"]
    assert outcome["status"] == "internal_verified"
    assert outcome["business_acceptance"] is False
    stored = rt.get_event(outcome["event_id"])
    out = stored["output"]
    assert stored["source_event_id"] == f"project-review:{rid}"
    assert out["independent_auditor"]["passed"] and not out["external_execution"]
    assert out["ai_specialists"]["reason"] == "subscription_review_no_exact_phase1_packet"
    assert out["ai_specialists"]["railway_inference_calls"] == 0
    assert writes[0]["project_request_id"] == rid
    assert writes[0]["trace_id"] == outcome["trace_id"]
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=outcome["trace_id"]).all()
        assert {t.action for t in tasks} == set(writes[0]["executed_roles"]) | {"auditor"}
        assert all(t.status == "done" and t.model_used == "native_deterministic" for t in tasks)
    source["source_version"] = "changed-after-write"
    replay = rt.poll_source_and_process()["project_review"]
    assert replay["status"] == "already_recorded"
    assert replay["event_id"] == outcome["event_id"]
    assert len(writes) == 1
    with get_session() as session:
        assert session.query(TaskModel).filter_by(trace_id=outcome["trace_id"]).count() == len(tasks)


def test_scheduled_poll_blocks_without_live_policy_before_crm_read(monkeypatch):
    from unittest.mock import Mock
    from services.integrations import business_source, governing_spec
    read = Mock(side_effect=AssertionError("CRM must not be read without policy"))
    enqueue = Mock()
    drain = Mock()
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {"health": "unavailable"})
    monkeypatch.setattr(business_source, "load_business_context", read)
    monkeypatch.setattr(rt, "enqueue_source_snapshot", enqueue)
    monkeypatch.setattr(rt, "process_pending", drain)
    assert rt.poll_source_and_process() == {
        "status": "blocked", "reason": "governing_spec_unavailable", "results": []}
    read.assert_not_called()
    enqueue.assert_not_called()
    drain.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"source_freshness": "unverified"},
    {"source_version": ""},
    {"source_coverage": {"לידים": {"sha256": "digest", "range_count": 1}}},
    {"health": "unavailable"},
])
def test_scheduled_poll_blocks_unverified_source(monkeypatch, patch):
    from unittest.mock import Mock
    from services.integrations import business_source, governing_spec
    source = context()
    source.update(source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    source.update(patch)
    monkeypatch.setattr(governing_spec, "load_governing_spec",
                        lambda: {"health": "read_ok", "revision": "v1"})
    monkeypatch.setattr(business_source, "load_business_context", lambda: source)
    enqueue = Mock()
    drain = Mock()
    monkeypatch.setattr(rt, "enqueue_source_snapshot", enqueue)
    monkeypatch.setattr(rt, "process_pending", drain)
    result = rt.poll_source_and_process()
    assert result["status"] == "blocked"
    assert result["reason"] == "business_source_unverified"
    enqueue.assert_not_called()
    drain.assert_not_called()


def test_scheduled_poll_reads_live_policy_then_complete_source_once(monkeypatch):
    from unittest.mock import Mock
    from services.integrations import business_source, governing_spec
    source = context()
    source.update(source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    order = []
    def policy():
        order.append("policy")
        return {"health": "read_ok", "revision": "v1"}
    def crm():
        order.append("crm")
        return source
    monkeypatch.setattr(governing_spec, "load_governing_spec", policy)
    monkeypatch.setattr(business_source, "load_business_context", crm)
    enqueue = Mock()
    drain = Mock(return_value=[])
    monkeypatch.setattr(rt, "enqueue_source_snapshot", enqueue)
    monkeypatch.setattr(rt, "process_pending", drain)
    assert rt.poll_source_and_process() == {"source_health": "read_ok", "results": []}
    assert order == ["policy", "crm"]
    enqueue.assert_called_once_with(source)
    drain.assert_called_once_with(context=source)


def test_scheduled_poll_stops_if_source_unverified_after_review(monkeypatch):
    from unittest.mock import Mock
    from scheduler import management_review
    from services.integrations import business_source, governing_spec
    source = context()
    source.update(source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    monkeypatch.setattr(governing_spec, "load_governing_spec",
                        lambda: {"health": "read_ok", "revision": "v1"})
    monkeypatch.setattr(business_source, "load_business_context",
                        Mock(side_effect=[source, {"health": "unavailable"}]))
    monkeypatch.setattr(management_review, "project_request_id", lambda ctx: "a" * 32)
    monkeypatch.setattr(management_review, "run_management_review",
                        Mock(return_value={"status": "internal_verified"}))
    enqueue = Mock()
    drain = Mock()
    monkeypatch.setattr(rt, "enqueue_source_snapshot", enqueue)
    monkeypatch.setattr(rt, "process_pending", drain)
    result = rt.poll_source_and_process()
    assert result["reason"] == "business_source_unverified_after_review"
    assert result["project_review"]["status"] == "internal_verified"
    enqueue.assert_not_called()
    drain.assert_not_called()



def test_request_only_tick_without_marker_does_not_scan_or_drain(monkeypatch):
    from services.integrations import business_source, governing_spec
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {"health": "read_ok", "revision": "v1"})
    monkeypatch.setattr(business_source, "project_request_probe", lambda: {"status": "idle"})
    read = Mock()
    drain = Mock()
    monkeypatch.setattr(business_source, "load_business_context", read)
    monkeypatch.setattr(rt, "process_pending", drain)
    assert rt.poll_source_and_process(request_only=True) == {
        "status": "skipped", "reason": "no_project_request", "results": []}
    read.assert_not_called()
    drain.assert_not_called()


def test_request_tick_readonly_receipt_and_replay_with_real_persistence(monkeypatch, caplog):
    from scheduler.management_review import PROJECT_SUBJECT
    from services.integrations import business_source, governing_spec
    rid = "b" * 32
    monkeypatch.delenv("ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID", raising=False)
    monkeypatch.delenv("ASHBEL_PROJECT_REVIEW_AI_REQUEST_ID", raising=False)
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED", "true")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-15T12:00:00+00:00",
                  source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")},
                  lead_review={"identified_records": 1, "active_unclosed_records": 1,
                               "missing_next_action": 0, "missing_followup_date": 0,
                               "dated_due_today": 0, "dated_overdue": 0})
    source["actions"].append({"subject": PROJECT_SUBJECT, "kind": "internal",
        "action": f"review\n[ashbel-project-review:{rid}]", "disposition": "actionable",
        "blocked_reasons": [], "due_date": None, "evidence": {"range": "'תור עבודה'!A13:H13",
        "note_sha256": "b" * 64}})
    monkeypatch.setattr(business_source, "project_request_probe", lambda: {"status": "request", "request_id": rid})
    monkeypatch.setattr(business_source, "load_business_context", lambda: source)
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {"health": "read_ok", "revision": "v1"})
    drain = Mock()
    monkeypatch.setattr(rt, "process_pending", drain)
    first = rt.poll_source_and_process(request_only=True)
    receipt = first["project_review"]
    assert first["status"] == "review_required" and receipt["background_review_verified"]
    assert receipt["qa_passed"] and receipt["writeback_status"] == "not_attempted"
    assert receipt["lead_review"] == source["lead_review"]
    assert receipt["external_execution"] is False
    assert receipt["model_specialists_status"] != "qa_verified_advice_only"
    assert "project_background_receipt" in caplog.text and rid in caplog.text
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=receipt["trace_id"]).all()
        assert {t.action for t in tasks} == set(receipt["executed_roles"]) | {"auditor"}
        assert all(t.status == "done" and t.model_used == "native_deterministic" for t in tasks)
    second = rt.poll_source_and_process(request_only=True)
    replay = second["project_review"]
    assert second["status"] == "skipped" and replay["status"] == "already_recorded"
    assert replay["trace_id"] == receipt["trace_id"] and replay["event_id"] == receipt["event_id"]
    assert replay["background_review_verified"] is True
    with get_session() as session:
        assert session.query(TaskModel).filter_by(trace_id=receipt["trace_id"]).count() == len(tasks)
    drain.assert_not_called()


def test_scoped_project_deal_priorities_has_persisted_decision_and_audit(monkeypatch, caplog):
    from scheduler.management_review import PROJECT_SUBJECT
    from services.integrations import business_source, governing_spec
    rid = "c" * 32
    monkeypatch.setenv("ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID", rid)
    monkeypatch.setenv("ASHBEL_PROJECT_REVIEW_AI_REQUEST_ID", rid)
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED", "true")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-15T12:00:00+00:00",
                  source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")},
                  lead_review={"identified_records": 1, "active_unclosed_records": 1,
                               "missing_next_action": 0, "missing_followup_date": 0,
                               "dated_due_today": 0, "dated_overdue": 0})
    source["actions"].append({"subject": PROJECT_SUBJECT, "kind": "internal",
        "action": f"review\n[ashbel-project-review:{rid}:deal-priorities]", "disposition": "actionable",
        "blocked_reasons": [], "due_date": None, "evidence": {"range": "'תור עבודה'!A13:H13",
        "note_sha256": "b" * 64}})
    source["actions"].append({"subject": "synthetic deal", "kind": "customer",
        "action": "review follow-up", "disposition": "actionable", "blocked_reasons": [],
        "due_date": "2026-12-15", "evidence": {"range": "'תור עבודה'!A5:H5"}})
    monkeypatch.setattr(business_source, "project_request_probe", lambda: {
        "status": "request", "request_id": rid, "review_scope": "deal_priorities"})
    monkeypatch.setattr(business_source, "load_business_context", lambda: source)
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {"health": "read_ok", "revision": "v1"})
    drain = Mock()
    monkeypatch.setattr(rt, "process_pending", drain)
    first = rt.poll_source_and_process(request_only=True)
    receipt = first["project_review"]
    assert first["status"] == "review_required" and receipt["background_review_verified"]
    assert receipt["qa_passed"] and receipt["writeback_status"] == "not_attempted"
    assert receipt["lead_review"] == source["lead_review"]
    assert receipt["external_execution"] is False
    assert receipt["model_specialists_status"] == "not_applicable"
    assert receipt["review_scope"] == "deal_priorities"
    assert receipt["lifecycle_review"]["financial_recognition"] is False
    assert '"lifecycle_review"' in caplog.text
    assert receipt["decision_refs"] == [{"range": "'תור עבודה'!A5:H5", "disposition": "actionable", "kind": "customer"}]
    stored = rt.get_event(receipt["event_id"])
    assert stored["output"]["ceo_decision"]["review_scope"] == "deal_priorities"
    assert not stored["output"]["ceo_decision"].get("management_reconciliation")
    assert "project_background_receipt" in caplog.text and rid in caplog.text
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=receipt["trace_id"]).all()
        assert {t.action for t in tasks} == set(receipt["executed_roles"]) | {"auditor"}
        assert all(t.status == "done" and t.model_used == "native_deterministic" for t in tasks)
    second = rt.poll_source_and_process(request_only=True)
    replay = second["project_review"]
    assert second["status"] == "skipped" and replay["status"] == "already_recorded"
    assert replay["trace_id"] == receipt["trace_id"] and replay["event_id"] == receipt["event_id"]
    assert replay["background_review_verified"] is True
    with get_session() as session:
        assert session.query(TaskModel).filter_by(trace_id=receipt["trace_id"]).count() == len(tasks)
    drain.assert_not_called()



def test_owner_specialist_provider_receipts_and_bounded_latency(monkeypatch):
    """Exercise provider-neutral receipts, schema and persisted QA without an SDK."""
    import time
    import importlib
    routing_module = importlib.import_module("routing.model_router")
    from services.business_events import ai_specialists as specialists
    from services.storage.models.base import new_uuid

    # Offline fixture of the supported provider adapter; no SDK/network call.
    monkeypatch.setenv("ASHBEL_SPECIALIST_PROVIDER", "openai")
    calls = []
    formats = []

    def fake_receipt(role, system, prompt, max_tokens, **options):
        calls.append(options["timeout"])
        formats.append((max_tokens, {"type": "json_schema",
                                     "schema": options["output_schema"]}))
        if "independent QA" in system:
            output, receipt = {"passed": True, "reason": "מקור תקין"}, "fixture-qa-receipt"
        else:
            output = {"assessment": "חסר מידע", "next_action": "בדיקה פנימית",
                      "missing": ["אישור"], "evidence_index": 1}
            receipt = "fixture-specialist-receipt"
        answer = routing_module.ProviderText(json.dumps(output))
        answer.actual_model = "fixture-model"
        answer.provider = "fixture"
        answer.provider_response_id = receipt
        answer.stop_reason = "end_turn"
        answer.measured_usage = {"input_tokens": 10, "output_tokens": 6}
        return answer

    monkeypatch.setattr("services.business_events.openai_responses.invoke", fake_receipt)
    event = {"id": new_uuid(), "source_ref": "ashbelos:owner-console"}
    trace_id = new_uuid()
    deadline = time.monotonic() + 90
    source = {"source_fingerprint": "fixture", "allowed_refs": ["fixture-range"]}
    finding = specialists._traced("sales", event, {"owner_model_deadline": deadline}, trace_id, source)
    assert finding["status"] == "completed_advice_only"
    assert finding["provider_response_id"] == "fixture-specialist-receipt"
    assert finding["measured_usage"] == {"input_tokens": 10, "output_tokens": 6}
    qa = specialists._traced_qa(event, trace_id, source, {"sales": finding}, deadline=deadline)
    assert qa["passed"] is True and qa["status"] == "provider_checked"
    assert qa["provider_response_id"] == "fixture-qa-receipt"
    assert qa["measured_usage"]["output_tokens"] == 6
    assert calls == [20, 18]
    assert formats[0][0] == 480 and formats[1][0] == 220
    assert formats[0][1]["type"] == formats[1][1]["type"] == "json_schema"
    assert formats[0][1]["schema"]["required"] == ["assessment", "next_action", "missing", "evidence_index"]
    assert finding["evidence_refs"] == ["fixture-range"] and finding["role"] == "sales"
    assert formats[1][1]["schema"]["required"] == ["passed", "reason"]
    assert finding["stop_reason"] == qa["stop_reason"] == "end_turn"
    with get_session() as s:
        for receipt in (finding, qa):
            task = s.get(TaskModel, receipt["task_id"])
            assert task.status == "done" and task.trace_id == trace_id
            assert task.output_data["provider_response_id"] == receipt["provider_response_id"]
    with pytest.raises(TimeoutError, match="owner_model_budget_exhausted"):
        routing_module.bounded_timeout(20, time.monotonic() + 2)
    elapsed = specialists._traced("sales", event, {"owner_model_deadline": time.monotonic()},
                                  trace_id, source)
    assert elapsed["status"] == "failed" and elapsed["error_code"] == "TimeoutError"
    assert calls == [20, 18]


def test_owner_review_new_delivery_retries_without_repeating_same_delivery():
    from flask import Flask
    from api.routes.commands import _business_review
    source = context()
    source["governing_spec"] = {"revision": "fixture-revision"}
    runtime = Mock()
    runtime.now.return_value = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)
    runtime.ingest_event.return_value = {"id": "fixture-event", "duplicate": False}
    runtime.get_event.return_value = {
        "status": "analyzed", "trace_id": "fixture-trace",
        "output": {"ceo_decision": {"review_message": "fixture"}, "external_execution": False,
                   "independent_auditor": {"passed": True}, "source_writeback": {"status": "not_attempted"}}}
    keys = []
    with Flask(__name__).app_context():
        for delivery in ("session-one/turn-a", "session-one/turn-a", "session-two/turn-a"):
            source["owner_review_delivery_id"] = delivery
            _, status = _business_review(runtime, "fixture", source, None, "portfolio",
                                         "ashbelos:owner-console", question="same text")
            assert status == 200
            keys.append(runtime.ingest_event.call_args.args[0]["source_event_id"])
    assert keys[0] == keys[1] and keys[0] != keys[2]
    assert "session" not in keys[0]


def test_truncated_provider_response_never_becomes_verified_advice(monkeypatch):
    import importlib
    from types import SimpleNamespace
    from services.business_events import ai_specialists as specialists
    routing_module = importlib.import_module("routing.model_router")
    monkeypatch.setenv("ASHBEL_SPECIALIST_PROVIDER", "openai")
    result = routing_module.ProviderText('{"role":"sales"}')
    result.actual_model = "fixture-model"
    result.provider = "fixture"
    result.provider_response_id = "fixture-truncated"
    result.measured_usage = {"output_tokens": 480}
    result.stop_reason = "max_tokens"
    monkeypatch.setattr("services.business_events.openai_responses.invoke", Mock(return_value=result))
    with pytest.raises(specialists.IncompleteProviderOutput) as e:
        specialists._invoke_model("specialist_review", "system", "prompt", structured=True)
    assert e.value.trace["provider_response_id"] == "fixture-truncated"
    assert e.value.trace["stop_reason"] == "max_tokens"


def test_owner_specialist_index_maps_only_to_actual_source():
    from services.business_events import ai_specialists as specialists
    data = {"assessment": "חסר מידע", "next_action": "לאמת תכולה", "missing": [],
            "evidence_index": 2}
    refs = ["'תור עבודה'!A2:H2", "'תור עבודה'!A5:H5"]
    accepted = specialists._validated(json.dumps(data), "finance", refs, indexed=True)
    assert accepted["role"] == "finance" and accepted["evidence_refs"] == [refs[1]]
    for bad in (0, 3, True, "1", None):
        with pytest.raises(ValueError, match="invalid_evidence_index"):
            specialists._validated(json.dumps({**data, "evidence_index": bad}),
                                   "finance", refs, indexed=True)
    with pytest.raises(ValueError, match="unsupported_outbound_or_money_claim"):
        specialists._validated(json.dumps({**data, "next_action": "שלחתי"}), "finance", refs, indexed=True)


def test_qa_separately_rejects_false_ceo_dependency_without_rejecting_good_advice(monkeypatch):
    from services.business_events import ai_specialists as specialists
    qa_model = Mock(return_value=json.dumps({"passed": True, "reason": "מקור נתמך",
                        "ceo_passed": False, "ceo_reason": "תלות לא הוכחה"}))
    monkeypatch.setattr(specialists, "_invoke_model", qa_model)
    result = specialists._independent_qa({"ceo_draft": "א תלוי בב",
                    "ceo_draft_sha256": "digest"}, {"sales": {"evidence_refs": ["A1"]}},
                    structured=True)
    assert result["passed"] is True and result["ceo_passed"] is False
    assert result["ceo_draft_sha256"] == "digest"
    assert qa_model.call_args.kwargs["draft_review"] is True


def test_native_coordination_retry_reuses_verified_completed_tasks_and_keeps_audit_gate():
    eid = rt.ingest_event(envelope('native-council-retry'))['id']
    clock = dt.datetime.now(dt.timezone.utc)
    original = rt._run_role
    first_failure = True

    def dispatch(role, event, ctx, trace_id, previous=None):
        nonlocal first_failure
        if role == 'finance' and first_failure:
            first_failure = False
            raise RuntimeError("private exception must not be exposed")
        return original(role, event, ctx, trace_id, previous)

    with patch.object(rt, '_run_role', side_effect=dispatch) as invoke:
        first = rt.process_event(eid, context=context(), clock=clock)
        assert first['status'] == 'retry'
        checkpoint = rt.get_event(eid)['output']['coordination_checkpoint']
        completed = checkpoint['completed']
        assert 'sales' in completed and 'finance' not in completed
        assert 'private exception' not in json.dumps(checkpoint)
        assert rt.get_event(eid)['output']['external_execution'] is False
        invoke.reset_mock()
        second = rt.process_event(eid, context=context(), clock=clock+dt.timedelta(minutes=10))
        assert second['status'] == 'analyzed'
        out = rt.get_event(eid)['output']
        assert set(out['coordination']['reused_roles']) == set(completed)
        assert all(out['departments'][r]['task_id'] == result['task_id']
                   for r, result in completed.items())
        assert not set(completed) & {c.args[0] for c in invoke.call_args_list}
        assert out['independent_auditor']['passed'] is True
        assert out['coordination']['ai_recommendations_revised'] is False
        assert any(q['from_role'] == 'finance' and q['to_role'] == 'sales'
                   for q in out['coordination']['consultations'])
        assert out['external_execution'] is False


def test_native_coordination_rejects_changed_context_checkpoint():
    eid = rt.ingest_event(envelope('native-council-changed'))['id']
    clock = dt.datetime.now(dt.timezone.utc)
    original = rt._run_role

    def fail_finance(role, event, ctx, trace_id, previous=None):
        if role == 'finance':
            raise RuntimeError("synthetic failure")
        return original(role, event, ctx, trace_id, previous)

    with patch.object(rt, '_run_role', side_effect=fail_finance):
        assert rt.process_event(eid, context=context(), clock=clock)['status'] == 'retry'
    saved = rt.get_event(eid)['output']['coordination_checkpoint']['completed']
    changed = context()
    changed['capacity_state'] = 'confirmed'
    result = rt.process_event(eid, context=changed, clock=clock+dt.timedelta(minutes=10))
    assert result['status'] == 'analyzed'
    out = rt.get_event(eid)['output']
    assert out['coordination']['reused_roles'] == []
    assert all(out['departments'][r]['task_id'] != saved[r]['task_id'] for r in saved)


@pytest.mark.parametrize("verified", [True, False])
def test_ceo_result_carries_deliberation_handoff_without_claiming_new_decision(monkeypatch, verified):
    # Historical provider is deliberately unavailable under spec 1.21. A
    # no-current-material event must not fabricate a model decision, even if
    # an old provider stub is available. General positive receipt flow is
    # covered in test_general_subscription_review.py.
    from services.business_events import ai_specialists
    provider=Mock(return_value={"status":"qa_verified_advice_only" if verified else "unverified"})
    monkeypatch.setattr(ai_specialists,"run_for_owner_review",provider)
    source=context()
    event=envelope("deliberation-handoff")
    event.update(event_type="source.snapshot",source_ref="ashbelos:owner-console",
        facts={"review_scope":"portfolio","snapshot_sha256":source["snapshot_sha256"]})
    eid=rt.ingest_event(event)["id"]
    assert rt.process_event(eid,context=source)["status"]=="analyzed"
    out=rt.get_event(eid)["output"]
    assert out["ai_specialists"]["reason"]=="subscription_review_no_exact_phase1_packet"
    assert out["ai_specialists"]["railway_inference_calls"]==0
    assert "department_deliberation" not in out["ceo_decision"]
    assert out["source_writeback"]["status"]=="not_attempted" and not out["external_execution"]
    provider.assert_not_called()


def test_scheduled_goal_review_persists_once_and_qa_rejects_invented_profit(monkeypatch):
    """Existing durable management event, source record only; no business writes."""
    from scheduler.management_review import run_management_review
    from services.business_events.departments import DepartmentExpert
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at="2026-12-27T07:30:00+02:00",
                  as_of_date_il="2026-12-27", source_freshness="verified_same_version",
                  source_version="10", marketing_paused=True,
                  governing_spec={"health": "read_ok", "revision": "v1.14",
                                  "text": "שגרת עבודה להשגת היעד העסקי 31.12.2026 15.2.2027 10.5.2027 100,000"},
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")},
                  lead_review={"identified_records": 859, "active_unclosed_records": 1,
                               "missing_next_action": 0, "missing_followup_date": 0,
                               "dated_due_today": 0, "dated_overdue": 0})
    source["actions"][0]["evidence"]["snapshot_sha256"] = source["snapshot_sha256"]
    source["actions"][0]["owner"] = "רכש"
    source["dashboard_metrics"] = {
        "status": "source_recorded_only", "snapshot_sha256": source["snapshot_sha256"],
        "reported_date": "02.12.2026", "metrics": {
            "records": {"value": "859", "basis": "מזהים", "ref": "לוח בקרה!A4:C4"},
            "actual_profit": {"value": "לא ידוע", "basis": "אין אסמכתאות", "ref": "לוח בקרה!A13:C13"},
            "monthly_profit_target": {"value": "100,000", "basis": "יעד", "ref": "לוח בקרה!A18:C18"}}}
    receipt = run_management_review(source)
    stored = rt.get_event(receipt["event_id"])
    out = stored["output"]
    progress = out["ceo_decision"]["goal_progress"]
    assert receipt["status"] == "review_required"
    assert receipt["goal_review"]["status"] == "baseline_evidence_required"
    assert receipt["goal_review"]["profit_gap_ils"] is None
    assert progress["weekly_review"]["metrics"]["actual_profit"]["state"] == "missing"
    assert len(progress["daily_priorities"]) == 1
    assert out["independent_auditor"]["passed"] and not out["external_execution"]
    replay = run_management_review(source)
    assert replay["duplicate"] and replay["event_id"] == receipt["event_id"]
    assert replay["goal_review"] == receipt["goal_review"]
    plan = receipt["daily_work_plan"]
    assert plan["readback_verified"] and plan["qa_passed"]
    assert plan["business_execution_verified"] is False
    assert plan["status"] == "source_bound_internal_plan"
    assert len(plan["actions"]) == 1 and plan["actions"][0]["execution"] == "internal_review_only"
    assert all(r["status"] == "live_readback_unverified" for r in plan["channel_readiness"].values())
    assert replay["daily_work_plan"] == plan
    assert receipt["business_acceptance"] is False
    assert rt.get_event(receipt["event_id"])["output"]["ceo_decision"]["goal_progress"] == progress
    # Browser not involved: consecutive scheduled occurrences and replay.
    for day in (28, 29, 30, 31):
        later = {**source, "fetched_at": f"2026-12-{day}T07:30:00+02:00", "as_of_date_il":f"2026-12-{day}"}
        next_receipt = run_management_review(later)
        assert next_receipt["event_id"] != receipt["event_id"]
        assert next_receipt["daily_work_plan"]["date"] == later["as_of_date_il"]
        assert next_receipt["source_comparison"]["state"] == "compared"
        assert next_receipt["business_acceptance"] is False
        assert run_management_review(later)["duplicate"]
    from copy import deepcopy
    forged = deepcopy(out["ceo_decision"])
    forged["goal_progress"]["monthly_profit_actual_ils"] = 50000
    audit = DepartmentExpert("auditor").analyze(stored, source, {
        "departments": out["departments"], "ceo_decision": forged})
    assert not audit["passed"] and "goal_progress_evidence_mismatch" in audit["violations"]



def test_canonical_reply_note_to_existing_department_review_and_audit():
    from services.integrations.verified_lead_intake import (
        HEADERS, BUSINESS_PHONE, record_reply, register_reply_review)
    from services.integrations.business_source import interpret_snapshot, WORK_HEADERS

    row=[""]*len(HEADERS)
    row[1]="מעקב"; row[7]="לקוח סינתטי"; row[11]="היסטוריה קיימת"
    row[12]="BIL-TEST-101"; row[15]="0500000001"
    rows=[list(HEADERS),row]
    receipt={"id":"synthetic-signed-reply","sender":"972500000001","channel":"whatsapp",
             "display_phone":BUSINESS_PHONE,"verified":True,"body":"synthetic reply requesting plans"}
    writes=[]
    def replace(n,old,new,expected):
        assert rows[n-1]==expected
        assert rows[n-1][11]==old
        rows[n-1][11]=new
        writes.append(n)
        return True
    def save():
        result=record_reply(receipt,row[12],"בקשת תוכניות לבדיקה",lambda:rows,replace)
        return register_reply_review(result,"synthetic-sheet-id",rt.ingest_event,rt.get_event)
    first=save()
    assert first["review_event_readback_verified"] and first["crm_written"]
    second=save()
    assert second["review_event_id"]==first["review_event_id"] and second["replayed"]
    assert len(writes)==1
    payload={"valueRanges":[{"values":[list(HEADERS[:31]),row[:31]]},
             {"values":[list(WORK_HEADERS),["ספק סינתטי","הכשרת ספק","2026-11-16","טרם הוכשרה חלופה","בעלים","","fixture","תפעול"],["מעקבי לידים"]]}]}
    context=interpret_snapshot(payload,"synthetic-sheet-id","2026-11-16T12:00:00+00:00")
    result=rt.process_event(first["review_event_id"],context=context)
    assert result["status"]=="analyzed"
    out=rt.get_event(first["review_event_id"])["output"]
    assert out["external_execution"] is False
    assert out["independent_auditor"]["passed"]
    assert out["ceo_decision"]["requires_owner_approval"] is True
    assert out["ceo_decision"]["next_action"]["verified_reply_lead"]["lead_id"]==row[12]
    assert out["departments"]["sales"]["verified_reply_lead"]["receipt"]==first["marker"]
    assert out["departments"]["finance"]["financial_truth"]["collected_ils"] is None
    assert out["ai_specialists"]["status"] in {"not_applicable","disabled"}
    with get_session() as session:
        tasks=session.query(TaskModel).filter_by(trace_id=result["trace_id"]).all()
        assert {t.action for t in tasks} == set(out["departments"]) | {"auditor"}
    from services.integrations.verified_lead_intake import prepare_reply_approval
    from services.storage.repositories.approval_repo import ApprovalRepository
    draft=prepare_reply_approval(receipt,row[12],"טיוטה לידיעת הבעלים",rows,rt.get_event(first["review_event_id"]))
    assert draft["status"]=="draft_ready" and not draft["sent_outreach"]
    repo=ApprovalRepository()
    approval=repo.create_canonical_reply_draft(draft["details"])
    assert repo.create_canonical_reply_draft(draft["details"]).id==approval.id
    assert approval.status=="pending"
    approved=repo.resolve(approval.id,status="approved",resolved_by="synthetic_owner")
    assert approved.status=="approved" and approved.details["draft_body"]==draft["details"]["draft_body"]
    # The independent reviewer must reject a source from which the marker vanished.
    from services.business_events.departments import DepartmentExpert
    context["prospect_records"][0].pop("reply_receipts")
    verdict=DepartmentExpert("auditor").analyze(rt.get_event(first["review_event_id"]),context,
        {"departments":out["departments"],"ceo_decision":out["ceo_decision"]})
    assert not verdict["passed"]



def test_verified_rfq_internal_task_is_persisted_once(monkeypatch):
    from flask import Flask
    import hashlib
    from api.routes import owner_chat
    from services.business_events import openai_responses
    from engines.lead_acquisition_engine import review_public_opportunities
    from tests.test_public_opportunities import SIGNAL, AREA, context as research_context
    day=dt.date(2026,12,29)
    s={**SIGNAL,"kind":"aluminum_rfq","deadline":"2027-01-05",
       "evidence_text":SIGNAL["evidence_text"]+" מכרז אלומיניום חלונות ותריסים 22 דירות עד 2027-01-05",
       "contact_route":"vendor_portal","contact_page_url":SIGNAL["source_url"],
       "contact_evidence":"פרויקט בדיקה רכש ספקים"}
    digest=hashlib.sha256(json.dumps(s,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    source={**context(),**research_context()}
    result=review_public_opportunities(source,[s],AREA,today=day,consulted_urls={s["source_url"]},
        source_checks={digest:{"status":"verified_current_page","source_url":s["source_url"],
            "checked_at":"2026-12-29T09:00:00+00:00","contact_route_verified":True,
            "contact_page_url":s["source_url"]}})
    task=result["candidates"][0]["internal_task"]
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED","true")
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_AREAS",AREA[0])
    scan=Mock(return_value=result)
    monkeypatch.setattr(openai_responses,"screen_live_opportunities",scan)
    data=envelope("synthetic-verified-rfq")
    data.update(event_type="source.snapshot",source_ref="ashbelos:owner-console",
                facts={"review_scope":"prospecting","snapshot_sha256":source["snapshot_sha256"],"areas":AREA})
    event_id=rt.ingest_event(data)["id"]
    assert rt.process_event(event_id,context=source)["status"]=="analyzed"
    out=rt.get_event(event_id)["output"]
    assert out["ceo_decision"]["public_opportunity_tasks"]==[task]
    assert out["source_writeback"]["status"]=="not_attempted"
    assert out["external_execution"] is False
    assert rt.process_event(event_id,context=source)["status"]=="not_claimed"
    assert rt.get_event(event_id)["output"]["ceo_decision"]["public_opportunity_tasks"]==[task]
    scan.assert_called_once()


def test_previous_public_review_due_survives_days_and_ignores_unverified_history():
    """Persisted canonical event readback, not new task storage."""
    task_id="b"*64
    for day,passed in (("2030-04-01",True),("2030-04-02",True),("2030-04-03",False)):
        event=envelope("daily-plan:"+day)
        event.update(source="scheduled_management",event_type="source.snapshot")
        ident=rt.ingest_event(event)["id"]
        with get_session() as db:
            row=db.get(BusinessEventModel,ident)
            row.status="analyzed"
            row.output={"source_fingerprint":"fixture-source",
                "independent_auditor":{"passed":True},
                "public_opportunity_research":{"canonical_snapshot_sha256":"fixture-source",
                    "projection_audit":{"passed":passed}},
                "ceo_decision":{"public_opportunity_tasks":[{"id":task_id if passed else "c"*64,
                                                             "internal_due":day}]}}
    assert rt._previous_public_task_dates("2030-04-05")=={task_id:"2030-04-01"}

def test_explicit_project_prospecting_on_friday_uses_all_axes_without_authorizing_writes(monkeypatch, caplog):
    from scheduler.management_review import PROJECT_SUBJECT, run_management_review
    from services.integrations import business_source, governing_spec
    from services.business_events import openai_responses
    rid = "d" * 32
    friday = dt.datetime(2027,1,1,8,tzinfo=dt.timezone.utc)
    monkeypatch.setattr(rt, "now", lambda: friday)
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_AREAS", "אריאל,פתח תקווה")
    monkeypatch.setenv("ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID", rid)
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "false")
    source = context()
    source.update(spreadsheet_id="synthetic", fetched_at=friday.isoformat(),
        as_of_date_il="2027-01-01", source_freshness="verified_same_version", source_version="10",
        source_coverage={name: {"sha256":"digest","range_count":2}
                         for name in ("לידים","תור עבודה","לוח בקרה")},
        lead_review={"identified_records":1,"active_unclosed_records":1,"missing_next_action":0,
                     "missing_followup_date":0,"dated_due_today":0,"dated_overdue":0})
    source["actions"].append({"subject":PROJECT_SUBJECT,"kind":"internal","disposition":"actionable",
        "action":f"private arbitrary text\n[ashbel-project-review:{rid}:prospecting]",
        "blocked_reasons":[],"due_date":None,"evidence":{"range":"'תור עבודה'!A13:H13"}})
    spec = {"health":"read_ok","revision":"v1"}
    monkeypatch.setattr(business_source,"project_request_probe",lambda:{"status":"request",
        "request_id":rid,"review_scope":"prospecting"})
    monkeypatch.setattr(business_source,"load_business_context",lambda:source)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:spec)
    scan=Mock(return_value={"status":"blocked","reason":"openai_pilot_lifetime_limit",
        "revenue_axis_coverage":{a:{"status":"research_blocked","reason":"openai_pilot_lifetime_limit"}
                                 for a in ("private_homes","residential_buildings","referral_partners")}})
    monkeypatch.setattr(openai_responses,"screen_live_opportunities",scan)
    daily=run_management_review({**source,"governing_spec":spec})
    daily_event=rt.get_event(daily["event_id"])
    assert daily_event["output"]["public_opportunity_research"]=={"status":"not_applicable","reason":"non_workday"}
    scan.assert_not_called()
    result=rt.poll_source_and_process(request_only=True)
    receipt=result["project_review"]
    stored=rt.get_event(receipt["event_id"])
    assert stored["status"]=="analyzed", stored
    assert stored["facts"]["review_scope"]=="prospecting"
    assert stored["facts"]["request_slot"]=="2027-01-01"
    assert "owner_question" not in stored["facts"]
    assert stored["output"]["external_execution"] is False
    assert stored["output"]["source_writeback"]["status"]=="not_attempted"
    scan.assert_called_once()
    assert scan.call_args.args[1]==["אריאל","פתח תקווה"]
    assert scan.call_args.kwargs["axis"]=="all"
    assert "project_business_aggregate" in caplog.text
    assert "private arbitrary text" not in caplog.text
    assert rt.poll_source_and_process(request_only=True)["project_review"]["event_id"]==receipt["event_id"]
    assert scan.call_count==1
    assert rt.get_event(daily["event_id"])["output"]==daily_event["output"]
    # Cross-day replay of the same marker is receipt-only, not a second run.
    source["as_of_date_il"]="2027-01-02"
    source["fetched_at"]="2027-01-02T08:00:00+00:00"
    monkeypatch.setattr(rt,"now",lambda:dt.datetime(2027,1,2,8,tzinfo=dt.timezone.utc))
    assert rt.poll_source_and_process(request_only=True)["project_review"]["status"]=="already_recorded"
    assert scan.call_count==1


def test_project_prospecting_rejects_stale_or_unverified_event_before_scan(monkeypatch):
    from scheduler.management_review import PROJECT_SUBJECT
    from services.business_events import openai_responses
    scan=Mock()
    monkeypatch.setattr(openai_responses,"screen_live_opportunities",scan)
    source=context()
    now=dt.datetime(2027,1,2,8,tzinfo=dt.timezone.utc)
    monkeypatch.setattr(rt,"now",lambda:now)
    source.update(spreadsheet_id="synthetic",as_of_date_il="2027-01-02")
    rid="e"*32
    data=envelope(f"project-review:{rid}")
    data.update(source="scheduled_management",source_ref="synthetic",event_type="source.snapshot",
                occurred_at="2027-01-01T08:00:00+00:00",
                facts={"project_request_id":rid,"review_scope":"prospecting","request_slot":"2027-01-01"})
    a=rt.ingest_event(data)["id"]
    assert rt.process_event(a,context=source)["reason"]=="project_request_not_verified"
    rid="f"*32
    source["actions"].append({"subject":PROJECT_SUBJECT,"kind":"internal","disposition":"actionable",
                              "action":f"[ashbel-project-review:{rid}:prospecting]"})
    data["source_event_id"]=f"project-review:{rid}"
    data["facts"]["project_request_id"]=rid
    b=rt.ingest_event(data)["id"]
    assert rt.process_event(b,context=source)["reason"]=="prospecting_request_expired"
    scan.assert_not_called()

@pytest.mark.parametrize("body,expected", [
    ("בואו נקבע פגישה","review_meeting_request"),
    ("שלחו לי את המפרט","review_document_or_quote_request"),
    ("מצורף מפרט","verify_document_receipt"),
    ("לא מעוניין. אל תפנו אליי יותר.","suppress_contact"),
])
def test_canonical_signed_reply_drives_evidence_bound_internal_action(body, expected):
    from services.integrations.verified_lead_intake import HEADERS, BUSINESS_PHONE, record_reply, register_reply_review
    from services.integrations.business_source import interpret_snapshot, WORK_HEADERS
    row=[""]*len(HEADERS)
    row[1]="מעקב"; row[7]="לקוח סינתטי"; row[11]="היסטוריה קיימת"
    row[12]="BIL-FIXTURE-201"; row[15]="0500000001"; row[38]="הסכמה מתועדת"
    rows=[list(HEADERS),row]
    receipt={"id":"synthetic-signed-stage2","sender":"972500000001","channel":"whatsapp",
        "display_phone":BUSINESS_PHONE,"verified":True,"body":body}
    def replace(n,old,new,expected_cells):
        assert rows[n-1]==expected_cells
        rows[n-1][11]=new
        return True
    saved=record_reply(receipt,row[12],"תקציר",lambda:rows,replace)
    event=register_reply_review(saved,"synthetic-sheet-id",rt.ingest_event,rt.get_event)
    assert event["review_event_readback_verified"]
    payload={"valueRanges":[{"values":[list(HEADERS[:31]),row[:31]]},
        {"values":[list(WORK_HEADERS),["ספק סינתטי","הכשרת ספק","2026-11-16","טרם הוכשרה חלופה","בעלים","","fixture","תפעול"],["מעקבי לידים"]]}]}
    context=interpret_snapshot(payload,"synthetic-sheet-id","2026-11-16T12:00:00+00:00")
    processed=rt.process_event(event["review_event_id"],context=context)
    assert processed["status"]=="analyzed"
    out=rt.get_event(event["review_event_id"])["output"]
    assert out["independent_auditor"]["passed"]
    decision=out["ceo_decision"]
    assert decision["code"]==expected
    assert decision["next_action"]["execution"]=="internal_review_only"
    assert decision["next_action"]["owner"]=="sales"
    assert decision["next_action"]["internal_due"]
    assert decision["requires_owner_approval"] and not out["external_execution"]
    if expected=="suppress_contact":
        assert context["prospect_records"][0]["contact_permission"]=="בוטלה"


def test_general_owner_review_without_subscription_packet_never_invents_model_advice(monkeypatch):
    """An unverified general context creates no subscription review or invented advice."""
    from services.business_events import ai_specialists
    provider=Mock(side_effect=AssertionError("Railway inference prohibited"))
    monkeypatch.setattr(ai_specialists,"run_for_owner_review",provider)
    source=context()
    event=envelope("general-subscription-gap")
    event.update(event_type="source.snapshot",source_ref="ashbelos:owner-console",
        facts={"review_scope":"portfolio","snapshot_sha256":source["snapshot_sha256"]})
    eid=rt.ingest_event(event)["id"]
    assert rt.process_event(eid,context=source)["status"]=="analyzed"
    out=rt.get_event(eid)["output"]
    assert out["independent_auditor"]["passed"] and not out["external_execution"]
    assert out["ai_specialists"]["reason"]=="subscription_review_no_exact_phase1_packet"
    assert out["ai_specialists"]["railway_inference_calls"]==0
    assert "department_deliberation" not in out["ceo_decision"]
    provider.assert_not_called()
