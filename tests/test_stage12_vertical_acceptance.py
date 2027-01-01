"""Independent fixture acceptance across real scheduler, QA task ledger, owner
web session/CSRF, canonical registration writer and deny-by-default transport.
Synthetic data only; external I/O replaced or explicitly prohibited.
"""
import datetime as dt
import hashlib
import hmac
import json
import re
import time
from urllib.parse import unquote
from unittest.mock import Mock, MagicMock
from zoneinfo import ZoneInfo
import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from services.storage import db as storage
from services.storage.models.business_event import BusinessEventModel
from services.storage.models.task import TaskModel
from services.storage.models.approval import ApprovalModel
from services.storage.models.message import MessageModel
from services.storage.models.scheduler_run import SchedulerRunModel
from services.business_events import runtime,openai_responses,ai_specialists,openai_pilot
from services.integrations import pricing_reference as prices,business_source,governing_spec,calendar
from services.integrations.verified_lead_intake import HEADERS
from scheduler import revenue_scheduler as rs
from scheduler.job_claim import run_scheduled_once
from scheduler.management_review import PROJECT_SUBJECT,run_management_review,read_daily_management_result
from api.routes import owner_web,owner_chat,webhooks
from events.event_bus import event_bus
from tests.test_business_events import context as base_context
from tests.test_public_opportunities import context as prospect_context

AXES=['private_homes','residential_buildings','referral_partners']
CITY='פתח תקווה'
WORKBOOK='fixture-sheet-key-0123456789'
OWNERKEY='fixture-owner-api-key-not-real'
REAL_DT=dt.datetime

@pytest.fixture
def setup(monkeypatch):
    engines=[]
    def make(day):
        fixed=REAL_DT.combine(day,dt.time(8),tzinfo=dt.timezone.utc)
        current=[fixed]
        class Frozen(REAL_DT):
            @classmethod
            def now(cls,tz=None):
                v=current[0]
                return cls.fromtimestamp(v.timestamp(),tz) if tz is not None else cls(v.year,v.month,v.day,v.hour,v.minute,v.second)
            @classmethod
            def utcnow(cls):
                v=current[0];return cls(v.year,v.month,v.day,v.hour,v.minute,v.second)
        monkeypatch.setattr(dt,'datetime',Frozen)
        monkeypatch.setattr(time,'time',lambda:current[0].timestamp())
        from services.integrations import stage2_progression
        monkeypatch.setattr(stage2_progression.inbox_after_delivery,'__kwdefaults__',{'clock':lambda:current[0].timestamp()})
        monkeypatch.setenv('BUSINESS_ID','ashbel')
        from scheduler import management_review
        monkeypatch.setattr(management_review,'datetime',Frozen)
        monkeypatch.setattr(owner_web,'datetime',Frozen)
        monkeypatch.setattr(runtime,'now',lambda:current[0])
        real_engine=create_engine('sqlite://',poolclass=StaticPool, connect_args={'check_same_thread': False})
        engines.append(real_engine)
        monkeypatch.setattr(storage,'engine',real_engine)
        monkeypatch.setattr(storage,'SessionLocal',sessionmaker(bind=real_engine,expire_on_commit=False))
        storage.create_all_tables()
        for k,v in {
            'ASHBEL_OPPORTUNITY_AREAS':CITY,
            'ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED':'true','ASHBEL_OPENAI_PILOT_ENABLED':'true',
            'ASHBEL_OPENAI_SPECIALIST_MODEL':'gpt-6-luna','ASHBEL_SPECIALIST_PROVIDER':'openai',
            'ASHBEL_AI_SPECIALISTS_ENABLED':'true','ASHBEL_MANAGEMENT_AI_ENABLED':'true',
            'ASHBEL_BUSINESS_EVENTS_ENABLED':'true','ASHBEL_MANAGEMENT_WRITEBACK_ENABLED':'false',
            'ASHBEL_CRM_WRITEBACK_ENABLED':'true','ASHBEL_SOURCE_SPREADSHEET_ID':WORKBOOK,
            'ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON':'{"type":"service_account","token_uri":"https://oauth2.googleapis.com/token"}',
            'OS_API_KEY':OWNERKEY,
            'META_APP_SECRET':'fixture-signature-secret','WA_PHONE_NUMBER_ID':'123456789',
            'WA_VERIFY_TOKEN':'fixture-verify-token','ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE':'972552523454',
        }.items(): monkeypatch.setenv(k,v)
        for flag in ('ASHBEL_PHASE1_BUSINESS_ACCEPTED','ASHBEL_PHASE2_OUTREACH_ENABLED','ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED','WA_ACCESS_TOKEN','WHATSAPP_ACCESS_TOKEN','ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE'):
            monkeypatch.delenv(flag,raising=False)
        monkeypatch.setattr(business_source,'enabled',lambda:True)
        monkeypatch.setattr(event_bus,'publish',Mock(return_value=None))
        monkeypatch.setattr(calendar,'read_owner_day',lambda day:{'status':'fixture_read_only','events':[]})
        monkeypatch.setattr(openai_pilot,'authorize',Mock(return_value=None))
        monkeypatch.setattr(openai_pilot,'budget_snapshot',Mock(return_value={'status':'verified_guard_ledger'}))
        forbidden=Mock(side_effect=AssertionError('No paid or real network call permitted'))
        monkeypatch.setattr(openai_responses,'research_public_opportunities',forbidden)
        monkeypatch.setattr('requests.sessions.Session.request',forbidden)
        names=['פרויקט בית בדיקה אנכית','פרויקט בניין בדיקה אנכית','משרד פיקוח בדיקה אנכית']
        domains=['vertical-private.test','vertical-building.test','vertical-partner.test']
        deadline=day+dt.timedelta(days=14)
        scopes=['בית פרטי בשלב שלד דרושים חלונות אלומיניום. מוזמנים לפנות בנושא האלומיניום',
                f'מגורים 22 דירות בשלב שלד. מכרז פתוח: בקשת הצעות מחיר לחלונות אלומיניום; הגשת הצעות עד {deadline}. מוזמנים לפנות בנושא האלומיניום לקבלת מסמכי מכרז. תנאי סף במסמכים',
                'ניהול פרויקטים פיקוח בנייה. מעוניינים בשיתוף פעולה עם ספקי אלומיניום; מוזמנים לפנות לשיתוף פעולה']
        pages={f'https://{d}/':{'headings':[n],'text':f'{n} {CITY} {scope}. פורסם {day} פנייה עסקית','links':[]} for d,n,scope in zip(domains,names,scopes)}
        monkeypatch.setenv('ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS',','.join(domains))
        read_pages=Mock(side_effect=pages.get)
        monkeypatch.setattr(openai_responses,'_public_page_reader',lambda *a:read_pages)
        tables={k:[[],[],[],list(header)] for k,(_,header) in prices._AUDIT_SHEETS.items()}
        for qid,typ,amount in [('AA1','הצעת מתחרה ללקוח','1000'),('BB2','הצעת ספק כוללת','650')]:
            tables['quotes'].append([qid+'-1',qid,'פרויקט עבר','2026-11-01','1','1000','1000','ללא','1','7000','הזזה','טריפלקס','ללא',amount,amount,'1',typ,'1','תיעוד','מקור'])
            tables['controls'].append([qid,'פרויקט עבר','1','1',amount,amount,'0','','','','מקור'])
        monkeypatch.setattr(prices,'_load_audit_tables',Mock(return_value=tables))
        ctx={**base_context(),**prospect_context()}
        spec={'health':'read_ok','revision':'fixture-1.19','text':'10ג. עומק מקצועי ותצוגת מחלקות; שגרת עבודה להשגת היעד העסקי 31.12.2026 15.2.2027 10.5.2027 100,000'}
        coverage={name:{'sha256':hashlib.sha256(name.encode()).hexdigest(),'range_count':1} for name in ('לידים','תור עבודה','לוח בקרה')}
        note='ייצור והתקנה לבתים פרטיים ובנייני מגורים עד 30 דירות; עבודה עם שותפי הפניה; מקדמה לפני רכש; יתרה במסירה; ללא התחייבות לפרויקט לפני מפרט'
        ctx.update(as_of_date_il=day.isoformat(),fetched_at=fixed.isoformat(),spreadsheet_id=WORKBOOK,
            source_version='fixture1',source_coverage=coverage,capacity_state='confirmed',marketing_paused=False,
            lead_acquisition_allowed=True,work_count=1,lead_count=0,decisions=[],governing_spec=spec,
            lead_review={k:0 for k in ('identified_records','active_unclosed_records','missing_next_action','missing_followup_date','dated_due_today','dated_overdue')},
            pipeline_counts={k:0 for k in ('חדש','מעקב','אין מענה','בטיפול','הצעה נשלחה','אחר')},
            dashboard_metrics={'status':'source_recorded_only','snapshot_sha256':ctx['snapshot_sha256'],
                'metrics':{k:{'label':k,'value':'לא אומת','ref':'fixture'} for k in ('actual_profit','monthly_profit_target','contracts','collected','cashflow','revenue','expected_collection','target_gap')}},
            actions=[{'subject':'ספק כללי','kind':'supplier','status':'ספק כשיר','action':'בדיקת קיבולת','disposition':'actionable','owner':'תפעול','due_date':None,'history':note,
                      'evidence':{'range':"'תור עבודה'!A2:H2",'source_reference':'מסמך כשירות ספק','note_sha256':hashlib.sha256(note.encode()).hexdigest(),'snapshot_sha256':ctx['snapshot_sha256']}}])
        monkeypatch.setattr(business_source,'load_business_context',lambda:ctx)
        monkeypatch.setattr(owner_chat,'load_business_context',lambda:ctx)
        monkeypatch.setattr(governing_spec,'load_governing_spec',lambda:spec)
        calls=[]
        def invoke(model,system,payload,**kw):
            calls.append((model,system))
            raise AssertionError('Railway inference forbidden in subscription bridge acceptance')
        monkeypatch.setattr(ai_specialists,'_invoke_model',invoke)
        rows=[list(HEADERS)]
        gsession=MagicMock();gsession.__enter__.return_value=gsession
        def sheet_get(url,**kwargs):
            response=MagicMock()
            if kwargs.get('params',{}).get('fields'):
                response.json.return_value={'sheets':[{'properties':{'sheetId':42,'title':'לידים'}}]}
            else:
                one=re.search(r'!A(\d+):AR\1$',unquote(url))
                response.json.return_value={'values':[list(rows[int(one.group(1))-1])] if one else [list(r) for r in rows]}
            return response
        gsession.get.side_effect=sheet_get
        def sheet_post(url,**kwargs):
            result=MagicMock()
            if url.endswith(':append'):
                assert kwargs['params']['valueInputOption']=='RAW'
                rows.extend([list(r) for r in kwargs['json']['values']])
            elif url.endswith(':batchUpdate'):
                changed=[]
                for req in kwargs['json']['requests']:
                    if 'updateCells' in req:
                        update=req['updateCells'];r=update['range'];index=r['startRowIndex'];col=r['startColumnIndex']
                        rows[index][col]=update['rows'][0]['values'][0]['userEnteredValue']['stringValue']
                        changed.append({})
                    elif 'findReplace' in req:
                        replace=req['findReplace'];r=replace['range'];index=r['startRowIndex'];col=r['startColumnIndex']
                        assert rows[index][col]==replace['find']
                        rows[index][col]=replace['replacement'];changed.append({'findReplace':{'occurrencesChanged':1}})
                    else: raise AssertionError('unexpected fixture Sheets mutation')
                result.json.return_value={'replies':changed}
            else: raise AssertionError('unexpected fixture Sheets endpoint')
            return result
        gsession.post.side_effect=sheet_post
        monkeypatch.setattr('google.oauth2.service_account.Credentials.from_service_account_info',Mock(return_value=object()))
        monkeypatch.setattr('google.auth.transport.requests.AuthorizedSession',Mock(return_value=gsession))
        app=Flask(__name__); app.register_blueprint(owner_web.bp,url_prefix='/api');app.register_blueprint(webhooks.bp,url_prefix='/api')
        client=app.test_client()
        # actual owner auth and CSRF checks, no authentication patch.
        assert client.get('/api/owner/session').status_code==401
        login=client.post('/api/owner/session',headers={'X-API-Key':OWNERKEY})
        assert login.status_code==200,login.json
        csrf=[login.json['data']['csrf']]
        def post(url,data,*,auth=True):
            res=client.post('/api/owner/'+url,json=data,headers={'X-Ashbel-CSRF':csrf[0]} if auth else {})
            return res
        def pg_fixture_lock():
            fake=MagicMock();fake.url.get_backend_name.return_value='postgresql';fake.begin.return_value.__enter__.return_value.execute.return_value.scalar.return_value=True
            monkeypatch.setattr(storage,'engine',fake)
        def set_day(new_day):
            current[0]=REAL_DT.combine(new_day,dt.time(8),tzinfo=dt.timezone.utc)
            ctx['as_of_date_il']=new_day.isoformat();ctx['fetched_at']=current[0].isoformat()
            renewed=client.post('/api/owner/session',headers={'X-API-Key':OWNERKEY})
            assert renewed.status_code==200;csrf[0]=renewed.json['data']['csrf']
        # Signed synthetic receipts and exact Meta transport fixtures only.
        phone_id='123456789';business_phone='972552523454';recipient='972500000001'
        consent_id='wamid.fixture.consent'
        def webhook(*,body=None,provider_id=consent_id,signed=True):
            stamp=str(int(time.time()))
            item={'messages':[{'from':recipient,'id':provider_id,'timestamp':stamp,'type':'text','text':{'body':body}}]}
            payload={'object':'whatsapp_business_account','entry':[{'changes':[{'field':'messages','value':{'metadata':{'phone_number_id':phone_id,'display_phone_number':business_phone},**item}}]}]}
            raw=json.dumps(payload,ensure_ascii=False).encode()
            signature='sha256='+hmac.new(b'fixture-signature-secret',raw,hashlib.sha256).hexdigest() if signed else 'sha256='+'0'*64
            return client.post('/api/webhooks/whatsapp',data=raw,content_type='application/json',headers={'X-Hub-Signature-256':signature})
        def meta_read(url,**kwargs):
            assert kwargs.get('allow_redirects') is False
            if url.endswith('/'+phone_id):
                response=MagicMock(status_code=200)
                response.json.return_value={'id':phone_id,'display_phone_number':business_phone}
                return response
            raise AssertionError('unexpected Meta fixture read')
        monkeypatch.setattr('requests.get',meta_read)
        # This harness stops before any real or simulated send: the exact
        # draft and linked consent remain distinct from transport activation.
        monkeypatch.setattr('requests.post',forbidden)
        def enable_fixture_meta():
            for k,v in {'WA_ACCESS_TOKEN':'fixture-token','ASHBEL_META_WABA_ID':'987654321','ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE':'fixture_template','ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE_LANGUAGE':'he','ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE_ID':'678901234'}.items(): monkeypatch.setenv(k,v)
        return dict(ctx=ctx,spec=spec,rows=rows,gsession=gsession,read_pages=read_pages,pages=pages,model_calls=calls,forbidden=forbidden,client=client,post=post,pg_fixture_lock=pg_fixture_lock,fixed=fixed,set_day=set_day,engine=real_engine,webhook=webhook,enable_fixture_meta=enable_fixture_meta,consent_id=consent_id)
    yield make
    for engine in engines:
        engine.dispose()


def unpack(res):
    assert res.status_code==200,res.json
    return res.json['data']

def refresh_canonical_snapshot(f, version):
    """Parse the exact canonical sheet response from the mocked source transport."""
    c=f['ctx']; supplier=c['actions'][0]
    work=[list(business_source.WORK_HEADERS),[supplier['subject'],supplier['action'],'',supplier['status'],supplier['owner'],supplier['history'],supplier['evidence']['source_reference'],''],[business_source.WORK_SECTION_END]]
    for action in c['actions']:
        if action.get('subject')==PROJECT_SUBJECT:
            work.insert(-1,[PROJECT_SUBJECT,action['action'],'','פתוח','','','',''])
    raw=[{'values':f['rows']},{'values':work}]
    source_hash=hashlib.sha256(json.dumps(raw,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    coverage={k:{**v,'rows':1000 if k=='לידים' else 50,'cols':44 if k=='לידים' else 8} for k,v in c['source_coverage'].items()}
    parsed=business_source.interpret_snapshot({'valueRanges':raw,'verified_coverage':coverage,'snapshot_sha256':source_hash,'source_version':version},WORKBOOK,c['fetched_at'])
    c.update({k:parsed[k] for k in ('snapshot_sha256','source_version','source_coverage','prospect_records','lead_review','lead_count','pipeline_counts','lead_followups')})
    c['actions'][0]['evidence']['snapshot_sha256']=source_hash
    return c


def complete_attested_fixture_review(f, event):
    """Exercise the real owner route and ledger using synthetic independent
    artifact receipts; this does not assert any platform model execution.
    """
    from tests.test_subscription_review_bridge import receipt
    from services.business_events import subscription_review as bridge
    research=event['output']['public_opportunity_research']
    assert all(r['phase1_decision']=='QUALIFIED' and not r['ready_for_approval'] for r in research['candidates'])
    status=event['output']['ai_specialists']
    assert status['status']==bridge.PENDING and status['railway_inference_calls']==0
    read=unpack(f['client'].get('/api/owner/subscription-review'))
    packet=next(p for p in read['packets'] if p['task_id']==status['task_id'])
    sample=research['candidates'][0]
    blocked=unpack(f['post']('opportunity-registration',{'event_id':event['id'],
        'opportunity_id':sample['opportunity_id'],'action':'preview'}))
    assert blocked['status']=='blocked' and not blocked['sent_outreach']
    result=unpack(f['post']('subscription-review',{'task_id':packet['task_id'],'receipt':receipt(packet),
        'confirm_independent_subscription_review':True}))
    assert result['status']==bridge.MODE and len(result['ready_for_approval'])==len(research['candidates'])
    assert not result.get('external_execution') and f['model_calls']==[]
    updated=runtime.get_event(event['id'])
    assert updated['output']['ai_specialists']['status']==bridge.MODE
    return updated


@pytest.mark.parametrize('axis',AXES)
def test_vertical_real_scheduler_to_registration(axis,setup,monkeypatch):
    f=setup(dt.date(2026,12,31)) # Thursday, eligible normal scheduler (fixture only).
    first=run_scheduled_once('daily_plan',rs._job_daily_plan,now=f['fixed'])
    assert first.get('event_id') and first.get('background_review_verified'), first
    assert first['business_acceptance'] is False
    event=complete_attested_fixture_review(f,runtime.get_event(first['event_id']));research=event['output']['public_opportunity_research']
    by_axis={r['revenue_axis']:r for r in research['candidates']}
    assert set(by_axis)==set(AXES),research
    assert all(r['ready_for_approval'] and r['phase1_decision']=='READY_FOR_APPROVAL' for r in by_axis.values()),event['output']['ai_specialists']
    with storage.get_session() as s:
        claim=s.get(SchedulerRunModel,('daily_plan','2026-12-31'));assert claim.status=='review_required'
        for r in by_axis.values():
            task=s.get(TaskModel,r['phase1_qa_task_id']);assert task.status=='done'
            assert task.type=='business_event_subscription_review'
            assert task.output_data['phase1_candidate_verdicts'][r['opportunity_id']]['passed'] is True
            assert task.output_data['platform_model_execution_independently_verified'] is False
            assert 'provider_response_id' not in task.output_data
    scans=f['read_pages'].call_count;models=len(f['model_calls'])
    duplicate=run_scheduled_once('daily_plan',rs._job_daily_plan,now=f['fixed'])
    assert duplicate['reason']=='already_claimed' and f['read_pages'].call_count==scans and len(f['model_calls'])==models
    overview=unpack(f['client'].get('/api/owner/overview'))
    assert overview['daily_management_result']['business_acceptance'] is False
    assert len(overview['daily_management_result']['candidates'])==3,overview['daily_management_result']
    candidate=by_axis[axis]; request={'event_id':event['id'],'opportunity_id':candidate['opportunity_id']}
    assert f['post']('opportunity-registration',{**request,'action':'preview'},auth=False).status_code==401
    preview=unpack(f['post']('opportunity-registration',{**request,'action':'preview'}))
    assert preview['status']=='route_draft_preview_only' and preview['registration_enabled'] is False,preview
    assert preview['review_details']['material_sha256']==candidate['phase1_qa_material_sha256']
    assert unpack(f['post']('opportunity-registration',{**request,'action':'approve_draft','review_digest':'x'}))['status']=='blocked'
    reviewed=unpack(f['post']('opportunity-registration',{**request,'action':'approve_draft','review_digest':preview['review_digest']}))
    assert reviewed['status']=='route_draft_approved_only' and not reviewed['sent_outreach']
    repeated=unpack(f['post']('opportunity-registration',{**request,'action':'approve_draft','review_digest':preview['review_digest']}))
    assert reviewed['approval_id']==repeated['approval_id']
    registration={**request,'action':'register','review_digest':preview['review_digest'],'approval_id':reviewed['approval_id'],'confirm_registration':True}
    assert unpack(f['post']('opportunity-registration',registration))['reason']=='phase2_registration_not_activated'
    assert len(f['rows'])==1 and f['gsession'].post.call_count==0
    # Simulate authorized flags and only advisory PG lock; DB readback and
    # source append transport fixture still exercise actual production writer.
    f['pg_fixture_lock']()
    monkeypatch.setenv('ASHBEL_PHASE1_BUSINESS_ACCEPTED','true');monkeypatch.setenv('ASHBEL_PHASE2_OUTREACH_ENABLED','true')
    result=unpack(f['post']('opportunity-registration',registration))
    assert result['status']=='registered_hold' and result['crm_written'] and not result['sent_outreach'],result
    assert f['gsession'].post.call_count==1 and len(f['rows'])==2
    row=f['rows'][1]; assert row[12]==result['lead_id'] and row[28]==candidate['source_url'] and not row[15] and not row[16]
    with storage.get_session() as s:
        approval=s.get(ApprovalModel,reviewed['approval_id']);assert approval.status=='approved' and approval.details['opportunity_id']==candidate['opportunity_id']
        reg_claim=s.query(BusinessEventModel).filter_by(source='canonical_phase2_registration').one()
        assert reg_claim.facts['approval_id']==reviewed['approval_id'] and reg_claim.facts['lead_id']==row[12]
        assert s.query(MessageModel).count()==0
    replay=unpack(f['post']('opportunity-registration',registration))
    assert replay['status']=='registered_hold' and replay['replayed'] and f['gsession'].post.call_count==1
    # A real source version changes after canonical registration; old Phase 1
    # evidence cannot authorize a new write or WhatsApp send. Exact registration
    # readback may remain valid as linkage patch lands (assert no extra writes).
    # Read the canonical row through the real snapshot parser (not a fabricated
    # prospect projection), exactly as the next source refresh would do.
    c=refresh_canonical_snapshot(f,'fixture2')
    assert c['prospect_records'][0]['external_source_key']==row[41] and c['prospect_records'][0]['source_history']==row[11]
    changed=unpack(f['post']('opportunity-registration',registration))
    assert changed['status'] in {'blocked','registered_hold'} and f['gsession'].post.call_count==1
    # Requalification using fresh public evidence and exact existing canonical
    # identity; no new lead or duplicate row. No new paid QA on Friday.
    f['set_day'](dt.date(2027,1,1));rid='c'*32
    c['actions'].append({'subject':PROJECT_SUBJECT,'kind':'internal','disposition':'actionable','action':f'[ashbel-project-review:{rid}:prospecting]','due_date':None,'blocked_reasons':[],'evidence':{'range':"'תור עבודה'!A3:H3"}})
    openai_pilot.budget_snapshot.return_value={'status':'verified_guard_ledger','research_admission_blocker':'fixture_lifetime_limit'}
    before_models=len(f['model_calls'])
    project=run_management_review(c,project_request=rid)
    updated=runtime.get_event(project['event_id']); current_research=updated['output']['public_opportunity_research']
    exact=next((r for r in current_research['candidates'] if r.get('opportunity_id')==candidate['opportunity_id']),None)
    assert exact and exact['registered_crm_lead_id']==row[12] and exact['new_discovery'] is False, current_research
    assert exact['ready_for_approval'] and exact['phase1_qa_reused'] and exact['phase1_qa_task_id']==candidate['phase1_qa_task_id']
    assert current_research['verified_new_leads']==0 and len(f['model_calls'])==before_models
    fresh_request={'event_id':updated['id'],'opportunity_id':candidate['opportunity_id']}
    fresh=unpack(f['post']('opportunity-registration',{**fresh_request,'action':'preview'}))
    assert fresh['status']=='route_draft_preview_only',fresh
    fresh_approval=unpack(f['post']('opportunity-registration',{**fresh_request,'action':'approve_draft','review_digest':fresh['review_digest']}))
    assert fresh_approval['status']=='route_draft_approved_only'
    fresh_replay=unpack(f['post']('opportunity-registration',{**fresh_request,'action':'register','review_digest':fresh['review_digest'],'approval_id':fresh_approval['approval_id'],'confirm_registration':True}))
    assert fresh_replay['status']=='registered_hold' and fresh_replay['lead_id']==row[12] and f['gsession'].post.call_count==1
    # Link a current, exact signed customer identity to this registered row;
    # an unverified phone, wrong project or wrong digest must not change it.
    body="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט "+candidate['project_name']
    assert f['webhook'](body=body,signed=False).status_code==401
    no_receipt=unpack(f['post']('opportunity-registration',{**fresh_request,'action':'link_preview','provider_message_id':''}))
    assert no_receipt['status']=='blocked' and f['gsession'].post.call_count==1
    assert f['webhook'](body=body).status_code==200
    link=unpack(f['post']('opportunity-registration',{**fresh_request,'action':'link_preview','provider_message_id':''}))
    assert link['status']=='signed_contact_link_preview' and link['link_details']['explicit_signed_opt_in'],link
    confirm={**fresh_request,'action':'link_confirm','provider_message_id':link['link_details']['provider_message_id'],'link_digest':link['link_digest'],'confirm_link':True}
    assert unpack(f['post']('opportunity-registration',{**confirm,'link_digest':'bad'}))['status']=='blocked'
    linked=unpack(f['post']('opportunity-registration',confirm))
    assert linked['status']=='signed_contact_linked_hold' and linked['crm_written'] and not linked['sent_outreach'],linked
    assert len(f['rows'])==2 and f['gsession'].post.call_count==2 and row[15]=='0500000001' and row[38]=='הסכמה מפורשת מתועדת'
    assert row[11].count(link['link_details']['receipt_marker'])==1
    assert unpack(f['post']('opportunity-registration',confirm))['status']=='link_already_verified'
    assert f['gsession'].post.call_count==2
    # Re-read after the link itself changes the canonical version. A new
    # scoped event can reuse the same material QA but must bind the current row.
    c['actions'][-1]['action']=f'[ashbel-project-review:{"d"*32}:prospecting]'
    c=refresh_canonical_snapshot(f,'fixture3')
    next_receipt=run_management_review(c,project_request='d'*32)
    next_event=runtime.get_event(next_receipt['event_id'])
    next_research=next_event['output']['public_opportunity_research']
    fresh_linked=next(r for r in next_research['candidates'] if r['opportunity_id']==candidate['opportunity_id'])
    assert fresh_linked['registered_crm_lead_id']==row[12] and fresh_linked['ready_for_approval'] and fresh_linked['phase1_qa_reused']
    assert fresh_linked['new_discovery'] is False and next_research['verified_new_leads']==0 and len(f['model_calls'])==before_models
    final_request={'event_id':next_event['id'],'opportunity_id':candidate['opportunity_id']}
    f['enable_fixture_meta']()
    draft=unpack(f['post']('opportunity-outreach-draft',{**final_request,'action':'preview'}))
    assert draft['status']=='first_contact_preview_only' and not draft['sent_outreach'],draft
    draft_approved=unpack(f['post']('opportunity-outreach-draft',{**final_request,'action':'approve','approval_digest':draft['approval_digest']}))
    assert draft_approved['status']=='first_contact_draft_approval_recorded' and not draft_approved['sent_outreach'] and not draft_approved['transport_authorized'],draft_approved
    # No real send: even exact signed consent and approved draft must STOP
    # while the distinct transport activation gate is not enabled.
    transport=unpack(f['post']('opportunity-outreach-transport',{**final_request,'action':'preview','approval_id':draft_approved['approval_id'],'consent_provider_message_id':f['consent_id']}))
    assert transport['status']=='blocked' and transport['reason']=='phase2_transport_not_activated' and not transport.get('sent_outreach'),transport
    assert f['forbidden'].call_count==0


def test_friday_project_true_source_but_no_new_paid_qa_stays_hold(setup):
    f=setup(dt.date(2027,1,1));rid='a'*32
    f['ctx']['actions'].append({'subject':PROJECT_SUBJECT,'kind':'internal','disposition':'actionable','action':f'[ashbel-project-review:{rid}:prospecting]','due_date':None,'blocked_reasons':[],'evidence':{'range':"'תור עבודה'!A3:H3"}})
    receipt=run_management_review(f['ctx'],project_request=rid)
    assert receipt.get('event_id'),receipt
    stored=runtime.get_event(receipt['event_id']); research=stored['output']['public_opportunity_research']
    assert {r['revenue_axis'] for r in research['candidates']}==set(AXES)
    assert all(r['phase1_decision'] in {'HOLD','QUALIFIED'} and not r['ready_for_approval'] for r in research['candidates'])
    assert stored['output']['ai_specialists']['status']=='awaiting_subscription_review'
    assert stored['output']['ai_specialists']['reason']=='subscription_specialists_and_independent_qa_required'
    assert f['model_calls']==[] and f['forbidden'].call_count==0
    c=research['candidates'][0]
    res=unpack(f['post']('opportunity-registration',{'event_id':stored['id'],'opportunity_id':c['opportunity_id'],'action':'preview'}))
    assert res['status']=='blocked' and not res.get('sent_outreach')


@pytest.mark.parametrize('material_changed',[False,True])
def test_friday_prior_qa_reuse_requires_exact_current_material(setup,material_changed):
    f=setup(dt.date(2026,12,31))
    first=run_scheduled_once('daily_plan',rs._job_daily_plan,now=f['fixed'])
    old=complete_attested_fixture_review(f,runtime.get_event(first['event_id'])); rows={r['revenue_axis']:r for r in old['output']['public_opportunity_research']['candidates']}
    assert len(rows)==3 and all(r['ready_for_approval'] for r in rows.values())
    model_calls=len(f['model_calls'])
    f['set_day'](dt.date(2027,1,1));rid='b'*32
    openai_pilot.budget_snapshot.return_value={'status':'verified_guard_ledger','research_admission_blocker':'fixture_lifetime_limit'}
    f['ctx']['actions'].append({'subject':PROJECT_SUBJECT,'kind':'internal','disposition':'actionable','action':f'[ashbel-project-review:{rid}:prospecting]','due_date':None,'blocked_reasons':[],'evidence':{'range':"'תור עבודה'!A3:H3"}})
    # Canonical CRM now contains a new marker, but supplier and deal material are unchanged.
    f['ctx']['snapshot_sha256']='e'*64; f['ctx']['source_version']='fixture2';f['ctx']['actions'][0]['evidence']['snapshot_sha256']='e'*64
    if material_changed:
        # Current public page contains a genuine new detail after old text;
        # revalidation must not hide the update behind a cached old excerpt.
        f['pages']['https://vertical-private.test/']['text']+=' תנאי התקנה חדשים ואפשרות לקבל מפרט נוסף.'
    receipt=run_management_review(f['ctx'],project_request=rid)
    current=runtime.get_event(receipt['event_id']); found={r['revenue_axis']:r for r in current['output']['public_opportunity_research']['candidates']}
    assert set(found)==set(AXES),json.dumps(current['output'].get('public_opportunity_research'),ensure_ascii=False)
    assert len(f['model_calls'])==model_calls and f['forbidden'].call_count==0
    for axis in AXES:
        row=found[axis]
        if material_changed and axis=='private_homes':
            assert 'תנאי התקנה חדשים' in row['scope_evidence'] and not row['ready_for_approval'] and not row.get('phase1_qa_reused')
        else:
            assert row['ready_for_approval'] and row['phase1_qa_reused'] and row['phase1_qa_task_id']==rows[axis]['phase1_qa_task_id'],(axis,row.get('phase1_missing_gates'),row.get('phase1_qa_material_sha256')==rows[axis].get('phase1_qa_material_sha256'))


def test_daily_direct_empty_skips_models_even_when_model_enabled(setup,monkeypatch):
    f=setup(dt.date(2026,12,31))
    monkeypatch.delenv('ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED',raising=False)
    for page in f['pages'].values():
        page['text']='מידע כללי ללא ראיה עסקית';page['headings']=['מידע']
    first=run_scheduled_once('daily_plan',rs._job_daily_plan,now=f['fixed'])
    event=runtime.get_event(first['event_id']);out=event['output']
    assert out['public_opportunity_research']['candidates']==[]
    assert f['read_pages'].called and f['model_calls']==[] and f['forbidden'].call_count==0
    assert out['ai_specialists']['reason']=='direct_collection_no_new_qualified_material'
