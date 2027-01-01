/**
 * shell.js — AshbelOS Operating Console Shell
 * Manages: profile badge, command bar, today strip, tab routing, intel rail.
 */
const Shell = (() => {
  'use strict';

  let _tab     = 'leads';
  let _intelOpen = false;

  // ── Boot ──────────────────────────────────────────────────────────────────
  const legacy = false; // Retired local-CRM command shell; single owner console.
  async function init() {
    if (legacy) {
      _setupApiModal();
      return;
    }
    const session = await API.ownerSession();
    if (session.success) _boot();
    else _setupApiModal(session._status === 401 ? '' : 'לא ניתן לאמת את החיבור כרגע.');
  }

  function _boot() {
    document.getElementById('apiModal').classList.add('hidden');
    if (!legacy) {
      _initBusinessChat();
      return;
    }
    document.getElementById('osShell').hidden = false;
    _loadProfile();
    _initCmdBar();
    _refreshTodayStrip();
    _loadIntelRail();
    switchTab('leads');
    setInterval(_refreshTodayStrip, 30_000);
    setInterval(_refreshBell, 30_000);
    if (typeof UploadModal !== 'undefined') UploadModal.init();
  }

  function _setupApiModal(error = '') {
    const modal = document.getElementById('apiModal');
    const input = document.getElementById('apiKeyInput');
    const submit = document.getElementById('apiKeySubmit');
    const feedback = document.getElementById('apiLoginError');
    feedback.textContent = error;
    modal.classList.remove('hidden');
    submit.onclick = async () => {
      const key = input.value.trim();
      if (!key || submit.disabled) return;
      submit.disabled = true;
      feedback.textContent = 'מאמת חיבור…';
      try {
        if (legacy) API.setKey(key);
        const res = legacy ? await API.get('/status') : await API.ownerLogin(key);
        input.value = '';
        if (res.success) { feedback.textContent = ''; _boot(); }
        else {
          API.clearKey();
          feedback.textContent = res.error || 'ההתחברות לא אומתה.';
        }
      } finally { submit.disabled = false; }
    };
    input.onkeydown = e => { if (e.key === 'Enter') submit.click(); };
    input.focus();
  }

  // ── Profile badge ─────────────────────────────────────────────────────────
  async function _loadProfile() {
    const el = document.getElementById('shProfileName');
    try {
      const res = await API.get('/businesses');
      if (res.success) {
        const active = res.active || res.data?.active || 'ashbel';
        const bizList = res.businesses || res.data?.businesses || [];
        const biz    = bizList.find(b => b.id === active);
        el.textContent = biz?.name || active;
      }
    } catch (_) {
      // Fallback: try to read from health or just show AshbelOS
      el.textContent = 'AshbelOS';
    }
  }

  async function _initBusinessChat() {
    document.getElementById('osShell').hidden = true;
    document.getElementById('businessChat').hidden = false;
    const thread = document.getElementById('chatThread');
    const composer = document.getElementById('chatCompose');
    const input = document.getElementById('chatInput');
    const send = document.getElementById('chatSend');
    const reset = document.getElementById('chatReset');
    const logout = document.getElementById('chatLogout');
    const status = document.getElementById('chatStatus');
    const fileInput = document.getElementById('chatFile');
    const attach = document.getElementById('chatAttach');
    const desk = document.getElementById('ownerDesk');
    const openDesk = document.getElementById('deskOpen');
    const nav = document.getElementById('deskNav');
    const body = document.getElementById('deskBody');
    let generation = 0, latestEvidence = null;
    const departmentRoles = {
      'מכירות':['sales'], 'שיווק ואסטרטגיה':['marketing','strategy'],
      'כספים':['finance'], 'הנדסה ורכש':['engineering','procurement','pricing'],
      'ביצוע':['operations'], 'לשכה וידע':['pmo','knowledge']
    };
    const roleNames = {sales:'מכירות',marketing:'שיווק',strategy:'אסטרטגיה',
      finance:'כספים',engineering:'הנדסה',procurement:'רכש',pricing:'תמחור',
      operations:'ביצוע',pmo:'לשכה',knowledge:'ידע'};
    function departmentResults(section, parent) {
      add(parent,'h3','תוצרי מומחים מהתשובה האחרונה');
      const roles = departmentRoles[section];
      const runs = latestEvidence?.runs || [];
      const results = runs.flatMap(r => {
        const statuses = r.council_coverage?.role_status || {};
        const listed = (r.specialists || []).map(x => ({...x, councilStatus:statuses[x.role], run:r}));
        // A held or unstarted department has no specialist receipt. Still
        // show its actual status instead of silently omitting it.
        for (const [role, councilStatus] of Object.entries(statuses)) {
          if (!listed.some(x => x.role === role)) listed.push({role, councilStatus, run:r});
        }
        return listed.filter(x => !roles || roles.includes(x.role));
      });
      if (!results.length) {
        add(parent,'p','אין תוצר מומחה מאומת בתשובה האחרונה למחלקה זו. אין כאן הפעלה חדשה.');
        return;
      }
      for (const result of results) {
        const card = add(parent,'section',null,'deskTile');
        add(card,'b',roleNames[result.role] || result.role);
        const verified = result.department_result;
        if (result.councilStatus?.status === 'blocked') {
          add(card,'p',result.councilStatus.reason === 'marketing_paused'
            ? 'שיווק מושהה לפי מדיניות העסק — לא הופעל.' : 'המחלקה חסומה — לא הופעלה.');
          continue;
        }
        if (result.councilStatus?.status === 'not_run') {
          add(card,'p','המומחה לא הופעל בסקירה זו. אין המלצה מאומתת.');
          continue;
        }
        if (!verified) {
          add(card,'p','תוצר לא אומת — אין להסתמך עליו.');
          continue;
        }
        add(card,'small','ייעוץ שנבדק ב־QA בעת התשובה, לא אישור ביצוע או נתון עדכני.');
        if (verified.initial) {
          add(card,'p','המלצה ראשונה: '+[verified.initial.assessment,verified.initial.next_action].filter(Boolean).join(' · '));
          add(card,'p','עדכון בעקבות דיון: '+verified.revision_reason);
        }
        if (verified.assessment) add(card,'p',verified.assessment);
        if (verified.next_action) add(card,'p','פעולה מומלצת: '+verified.next_action);
        if (verified.missing?.length) add(card,'small','חסר: '+verified.missing.join(' · '));
        add(card,'small','מקור במועד התשובה: '+(verified.evidence_refs || []).join(' · ')+
          ' | גרסת מקור: '+(latestEvidence.source_version || 'לא ידועה'));
        add(card,'small','מזהה בדיקה: '+(result.run.qa_task_id || 'לא זמין'));
      }
    }
    function add(parent, tag, text, cls) {
      const el = document.createElement(tag);
      if (cls) el.className = cls;
      if (text != null) el.textContent = text;
      parent.appendChild(el);
      return el;
    }
    function cards(rows, parent = body) {
      const grid = add(parent, 'div', null, 'deskGrid');
      for (const [label, value, note] of rows) {
        const tile = add(grid, 'div', null, 'deskTile');
        add(tile, 'span', label);
        add(tile, 'b', value ?? 'לא ידוע');
        if (note) add(tile, 'small', note);
      }
    }
    function scenario() {
      add(body, 'h3', 'בדיקת עסקה · אומדן מקומי בלבד');
      add(body, 'small', 'שקלים לפני מע״מ. אין שמירה או שינוי מחירון. יש להזין אפס במפורש כשאין עלות. אין להחיל הנחה שנייה על מחיר נטו.');
      const grid = add(body, 'div', null, 'deskGrid');
      const fields = ['מכירה','ייצור זכאי לפני הנחה','ייצור אחר נטו','הנחת תרחיש באחוזים','מדידה והתקנה','הובלה, הוצאות ורזרבה','תקבולים עד התשלום הראשון','תשלומים עד אותו מועד'].map(label => {
        const node = add(add(grid,'label',label,'deskTile'),'input');
        node.inputMode = 'decimal'; node.dir = 'ltr'; node.autocomplete = 'off';
        return node;
      });
      const result = add(body,'div',null,'deskNote');
      const money = n => (n/100).toLocaleString('he-IL',{maximumFractionDigits:2}) + ' ₪';
      function compute() {
        const values = fields.map(f => /^\d{1,8}(?:\.\d{1,2})?$/.test(f.value.trim()) ? Math.round(Number(f.value)*100) : NaN);
        const [sale,base,other,rate,install,extra,inflow,outflow] = values;
        result.replaceChildren();
        if (!values.slice(0,6).every(Number.isFinite) || !sale || rate>10000 || base+other<=0) {
          result.textContent = 'נדרשים מחיר מכירה וייצור חיוביים, כל העלויות והנחה בין 0 ל־100. אין תוצאה לפני השלמה.';
          return;
        }
        const cost = base+other+install+extra, saving = Math.round(base*rate/10000);
        const profit = sale-cost+saving;
        add(result,'b','רווח ללא הנחה ' + money(sale-cost));
        add(result,'p','חיסכון מותנה ' + money(saving) + ' · עלות בתרחיש ' + money(cost-saving));
        add(result,'b',(profit<0?'הפסד':'רווח')+' בתרחיש '+money(Math.abs(profit))+' · '+(100*profit/sale).toFixed(1)+'% מהמכירה');
        add(result,'p',Number.isFinite(inflow+outflow) && inflow<=sale ?
          'פער מימון בנקודת התשלום ' + money(Math.max(0,outflow-inflow)) : 'פער מימון לא ידוע. יש להשלים תקבולים ותשלומים תקינים.');
        add(result,'small','יש לאמת הנחה ותכולה מול הספק. הבדיקה אינה מכסה מועדי תשלום נוספים.');
      }
      fields.forEach(f => f.oninput = compute); compute();
    }
    async function replyApprovals() {
      const token=++generation;
      body.replaceChildren();
      for (const b of nav.children) b.setAttribute('aria-pressed', String(b.textContent === 'אישורי תשובות'));
      add(body,'h3','תשובות WhatsApp לאישור');
      add(body,'small','אישור טיוטה אינו שולח הודעה. שליחה דורשת אישור נוסף והסכמה מתועדת.');
      const res=await API.ownerReplyApprovals();
      if (!desk.open || token!==generation) return;
      if (res._status===401) { desk.close(); needLogin(); return; }
      if (!res.success) { add(body,'p',res.error || 'האישורים לא אומתו.'); return; }
      if (!res.data.send_enabled) add(body,'p','השליחה החיצונית כבויה כרגע. ניתן לבדוק ולאשר טיוטות בלבד.','deskNote');
      if (!res.data.approvals?.length) add(body,'p','אין תשובות קנוניות ממתינות או מאושרות.');
      for (const item of res.data.approvals || []) {
        const card=add(body,'section',null,'deskTile');
        add(card,'b','ליד '+(item.lead_id || 'לא אומת'));
        add(card,'p','אל: '+(item.phone || 'לא אומת')+' · מהמספר '+(item.business_phone || 'לא אומת'));
        const draft=add(card,'p',item.draft_body || 'טיוטה חסרה');
        draft.style.whiteSpace='pre-wrap'; draft.style.overflowWrap='anywhere';
        add(card,'small',item.status==='approved' ? 'טיוטה מאושרת' : 'ממתינה לאישור');
        const info=add(card,'p','');
        const buttons=[];
        async function act(action, extra={}) {
          buttons.forEach(b=>b.disabled=true);
          info.textContent='בודק את הפעולה…';
          const result=await API.ownerReplyApproval(item.id,{action,draft_sha256:item.draft_sha256,...extra});
          if (!desk.open || token!==generation) return;
          if (!result.success) {
            info.textContent='התוצאה לא אומתה. אין לשלוח שוב; רענן כדי לבדוק אסמכתה.';
            return;
          }
          if (action==='approve' || action==='deny') { await replyApprovals(); return; }
          const status=result.data?.status;
          info.textContent=status==='accepted'
            ? (result.data.delivery_verified?'המסירה אומתה.':'Meta קיבלה את ההודעה; מסירה טרם אומתה.')
            : status==='blocked'?'השליחה נחסמה: '+(result.data.reason || 'תנאי סף חסרים')
            : 'תוצאה לא ודאית — אין לשלוח מחדש; נדרש בירור אסמכתה.';
          if (status==='accepted') info.textContent+=' '+(result.data.crm_note_status==='verified'
            ? 'תיעוד CRM אומת בקריאה חוזרת.' : 'תיעוד CRM טרם אומת; ניתן לבדוק שוב ללא שליחה.');
        }
        if (item.status==='pending') {
          const approve=add(card,'button','אשר טיוטה בלבד'); approve.type='button'; buttons.push(approve);
          approve.onclick=()=>act('approve');
          const deny=add(card,'button','דחה'); deny.type='button';buttons.push(deny);
          deny.onclick=()=>act('deny');
        } else if (item.attempt_status) {
          const states={sent:'Meta קיבלה; מסירה טרם אומתה',delivered:'מסירה אומתה',read:'קריאה אומתה',
            failed:'הספק דיווח על כשל; אין לשלוח מחדש',send_claimed:'תוצאה בבירור; אין לשלוח מחדש',
            send_unknown:'תוצאה לא ודאית; אין לשלוח מחדש'};
          add(card,'p',states[item.attempt_status] || 'תוצאה לא אומתה; אין לשלוח מחדש.');
          if (item.crm_note_verified) add(card,'small','תיעוד CRM אומת בעת הפעולה.');
          else if (item.can_reconcile) {
            const reconcile=add(card,'button','אמת תיעוד CRM ללא שליחה');reconcile.type='button';buttons.push(reconcile);
            reconcile.onclick=()=>act('reconcile',{provider_message_id:item.provider_message_id});
          }
        } else if (item.can_request_send) {
          const label=add(card,'label',null);
          const consent=add(label,'input');consent.type='checkbox';
          label.append(document.createTextNode(' אימתתי הסכמת הלקוח לתשובה המדויקת הזאת'));
          const send=add(card,'button','שלח את התשובה המאושרת');send.type='button';send.disabled=true;buttons.push(send);
          consent.onchange=()=>send.disabled=!consent.checked;
          send.onclick=()=>{
            if (!consent.checked) return;
            consent.disabled=true;
            act('send',{provider_message_id:item.provider_message_id,confirm_send:true,confirm_customer_consent:true});
          };
        } else add(card,'small','שליחה אינה זמינה: נדרשים שער הפעלה ואסמכתת הודעה חתומה בתוקף.');
      }
    }
    function candidateCards(parent,candidates,eventId) {
          const group=add(parent,'details');
          add(group,'summary','מועמדויות לבירור ('+candidates.length+')');
          const filter=add(group,'input');
          filter.placeholder='סינון לפי עיר, ציר, סטטוס או מקור';
          const results=add(group,'ul');
          for (const candidate of candidates) {
            const row=add(results,'li');
            row.dataset.search=[candidate.project_name,candidate.city,candidate.revenue_axis,candidate.source_url,candidate.phase1_decision].join(' ').toLowerCase();
            const title=add(row,'span',candidate.project_name+' · '+candidate.city+' · '+(candidate.phase1_decision || 'HOLD')+' · '+candidate.next_action);
            const evidence=add(row,'details');
            add(evidence,'summary','פרטי החלטה וראיות');
            const route=candidate.contact_route || {};
            const task=candidate.internal_task || {};
            for (const [label,value] of [
              ['צורך ושלב',candidate.project_stage],
              ['תאריך פרסום',candidate.published_date],
              ['אימות אחרון',candidate.source_checked_at],
              ['ערוץ עסקי',route.status],
              ['נתיב המקור',route.source_url],
              ['הרשאת בירור',route.permission_verified===true?'אומתה לבירור בלבד':'לא אומתה'],
              ['מקבל החלטה',route.decision_maker],
              ['סיכוי',candidate.likelihood],
              ['נימוק',candidate.likelihood_reason],
              ['אחראי',task.owner],
              ['מועד',task.internal_due],
              ['ראיה',candidate.scope_evidence],
              ['חסרים',(candidate.phase1_missing_gates || []).join(' · ')]
            ]) add(evidence,'p',label+': '+(value || 'לא אומת'));
            const council=candidate.council_decision || {};
            const commercial=candidate.commercial_evidence || {};
            if (council.reason) add(evidence,'p','הכרעת מנכ״ל: '+council.reason);
            for (const alt of council.alternatives || []) add(evidence,'p','חלופה: '+alt);
            for (const finding of candidate.council_findings || []) {
              add(evidence,'p',finding.role+' · '+(finding.assessment || 'לא אומת'));
              if (finding.open_questions?.length) add(evidence,'small',finding.open_questions.join(' · '));
            }
            const deliberation=candidate.subscription_review;
            if(deliberation) {
              const panel=add(evidence,'details');panel.open=true;
              add(panel,'summary','סיעור מוחות במנוי ChatGPT/Work');
              if(deliberation.status==='awaiting_subscription_review') add(panel,'p','ממתין להפעלת הסוכנים — טרם התקבלה ביקורת.');
              else if(deliberation.status==='subscription_agent_attested') {
                add(panel,'small','אסמכתה שהוגשה ממסלול המנוי; אימות ביצוע עצמאי בפלטפורמה לא הוכח בשרת.');
                add(panel,'small','משימת סיעור: '+deliberation.task_id);
                const phaseNames={initial:'חוות דעת',peer:'תגובה לעמיתים',ceo:'הכרעת מנכ״ל',qa:'בקרת איכות'};
                for(const a of deliberation.artifacts || []) {
                  add(panel,'h4',(phaseNames[a.phase] || a.phase)+' · '+a.role);
                  add(panel,'p',a.text);
                  if(a.peer_finding) add(panel,'small',a.peer_finding.reason);
                  if(a.determination) add(panel,'small',(a.determination.passed?'עבר: ':'לא עבר: ')+a.determination.reason);
                  add(panel,'small','אסמכתה: '+a.task_ref);
                }
              } else add(panel,'p','אסמכתת סקירה לא אומתה — מעוכב.');
            }
            for (const [role,gaps] of Object.entries(commercial.open_questions || {})) {
              if (gaps.length) add(evidence,'p',role+': '+gaps.join(' · '));
            }
            if (commercial.deferred_before_commitment?.length)
              add(evidence,'p','לפני התחייבות: '+commercial.deferred_before_commitment.join(' · '));
            if (commercial.tender_eligibility_verified===false) add(evidence,'p','כשירות להגשת מכרז טרם אומתה.');
            add(evidence,'p','רווח בפועל: לא אומת · ללא התחייבות');
            let draft=null;
            if (candidate.ready_for_approval && candidate.approval_draft && candidate.phase1_decision!=='REJECT') {
              draft=add(row,'details');
              add(draft,'summary','טיוטה מוכנה לאישור — לא נשלחה');
              add(draft,'p',candidate.approval_draft);
              const registration=add(draft,'button','אמת נתיב עסקי ורישום');
              registration.type='button';
              const registerStatus=add(draft,'p','רישום פנימי בלבד. נתיב ציבורי אינו אישור שליחה.');
              let registerMode='preview', routeReview=null, routeApproval=null;
              registration.onclick=async()=> {
                registration.disabled=true;
                const common={event_id:candidate.event_id || eventId, opportunity_id:candidate.opportunity_id};
                const payload=registerMode==='register' ? {...common,action:'register',
                    review_digest:routeReview.review_digest,approval_id:routeApproval,confirm_registration:true}
                  : registerMode==='approve_draft' ? {...common,action:'approve_draft',review_digest:routeReview.review_digest}
                  : {...common,action:'preview'};
                const action=registerMode;
                const response=await API.ownerOpportunityRegistration(payload);
                const data=response.data || {};
                if(data.status==='route_draft_preview_only') {
                  routeReview=data; registerMode='approve_draft';
                  registerStatus.textContent='נתיב עסקי אומת לבירור בלבד: '+data.review_details.contact_route.source_url+' · '+data.review_details.draft_body;
                  registration.textContent='אשר טיוטת בירור בלבד';
                } else if(data.status==='route_draft_approved_only') {
                  routeApproval=data.approval_id;
                  registerStatus.textContent='אישור טיוטה תועד. '+(data.registration_enabled?'רישום CRM דורש אישור נפרד.':'הרישום חסום עד קבלת שלב 1 והרשאת הפעלה.');
                  if(data.registration_enabled) {registerMode='register';registration.textContent='אשר רישום פנימי ב-CRM';}
                  else {registerMode='preview';registration.textContent='בדוק מצב והרשאות';}
                } else if(data.status==='registered_hold') {
                  registerStatus.textContent='הרישום אומת בקריאה חוזרת. מזהה '+data.lead_id+' · נדרש אימות מחדש של המקור וערוץ פנייה מורשה. לא נשלחה הודעה.';
                  return;
                } else {
                  registerStatus.textContent='ממתין לאימות: '+(data.reason || 'לא אומתה תוצאה');
                  if(action==='register') {registerStatus.textContent+=' · אין לנסות שוב לפני בדיקת הרשומה.';return;}
                  registerMode='preview';routeReview=null;routeApproval=null;registration.textContent='אמת נתיב עסקי ורישום';
                }
                registration.disabled=false;
              };
              if(candidate.registered_crm_lead_id) {
                const link=add(draft,'button','בדוק הודעת לקוח חתומה לקישור');
                link.type='button';
                const linkStatus=add(draft,'p','קישור נמען לרשומה קיימת בלבד. אין בו אישור שליחה.');
                let linkPreview=null;
                link.onclick=async()=> {
                  link.disabled=true;
                  const common={event_id:candidate.event_id || eventId,opportunity_id:candidate.opportunity_id};
                  const confirming=Boolean(linkPreview);
                  const payload=confirming?{...common,action:'link_confirm',provider_message_id:linkPreview.link_details.provider_message_id,
                      link_digest:linkPreview.link_digest,confirm_link:true}:{...common,action:'link_preview',provider_message_id:''};
                  const response=await API.ownerOpportunityRegistration(payload);
                  const data=response.data || {};
                  if(data.status==='signed_contact_link_preview') {
                    linkPreview=data;
                    linkStatus.textContent='נמען '+data.link_details.recipient+' · רשומה '+data.link_details.lead_id+
                      ' · הודעה חתומה: '+data.receipt_body+' · הרשאה לאחר אימות: '+data.link_details.permission_after_link;
                    link.textContent='אשר קישור מדויק לרשומת CRM בלבד';
                  } else if(['signed_contact_linked_hold','link_already_verified'].includes(data.status)) {
                    linkStatus.textContent='הקישור אומת. נדרש אימות מקור והחלטה עדכניים לפני כל פנייה. לא נשלחה הודעה.';
                    return;
                  } else {
                    linkStatus.textContent='ממתין לאימות: '+(data.reason||'לא אומתה תוצאה');
                    if(confirming) {linkStatus.textContent+=' · אין לנסות שוב לפני בדיקת הרשומה.';return;}
                    linkPreview=null;
                  }
                  link.disabled=false;
                };
              }
              const review=add(draft,'button','אמת יעד וטיוטה');
              review.type='button';
              const reviewStatus=add(draft,'p','ללא פנייה אוטומטית.');
              let approvalDigest=null, supersedesDraft=null, transportApproval=null, transportPreview=null;
              const transportStatus=add(draft,'p','');
              const responsePanel=add(draft,'section');
              const showResponse=result=> {
                responsePanel.replaceChildren();
                const actions={review_customer_response:'להמתין לתגובה מתועדת',review_verified_inbound:'לבדוק תשובה חתומה ולשייך ל-CRM',
                  review_no_response_hold:'אין תשובה מתועדת עד מועד המעקב; להחליט על המתנה או טיוטה נפרדת',
                  suppress_contact:'להפסיק פנייה',record_refusal_review:'לתעד סירוב ולבדוק פנימית',
                  verify_decision_maker_internally:'לאמת מקבל החלטה חלופי פנימית',review_meeting_request:'לבחון הצעת פגישה',
                  verify_meeting_agreement:'לאמת הסכמה למועד פגישה',prepare_agreed_meeting_calendar:'להכין רישום ביומן במועד שסוכם',
                  verify_document_receipt:'לאמת קבלת מסמך',review_received_specification:'להעביר מפרט שהתקבל לבדיקת הנדסה',
                  review_received_attachment:'לבדוק את האסמכתה המצורפת',review_document_or_quote_request:'לבחון בקשת מפרט או מידע',
                  review_requested_details:'לבחון פרטים שהתבקשו',review_next_business_step:'לבחון קידום עסקי',
                  review_reply_internally:'לבדוק תשובה פנימית',verify_provider_status:'לאמת אסמכתת ספק',review_failed_delivery:'לבחון כשל מסירה',
                  review_provider_rejection:'לבחון דחיית ספק',verify_inbound_history:'לאמת היסטוריית תשובות',review_ambiguous_inbound:'לברר תשובות לא חד-משמעיות'};
                if(result.next_action) add(responsePanel,'p','הצעד הבא: '+(actions[result.next_action]||'בדיקה פנימית')+
                  (result.action_owner?' · אחראי: '+(result.action_owner==='engineering'?'הנדסה':'מכירות'):'')+
                  (result.internal_due?' · מועד: '+result.internal_due:''));
                if(result.canonical_reply_review_verified) add(responsePanel,'small','שיוך תשובה קנונית ובקרת החלטה אומתו.');
                if(result.calendar_draft?.needs_approval && !result.calendar_draft.event_created) {
                  const a=add(responsePanel,'a','בדוק ואשר רישום ביומן במועד שסוכם (טרם נוצר אירוע)');
                  a.href=result.calendar_draft.deep_link;a.target='_blank';a.rel='noopener noreferrer';
                  if(result.calendar_digest && transportApproval && result.inbound_provider_message_id) {
                    const exact=add(responsePanel,'button','אשר רישום ביומן: '+result.calendar_draft.meeting_date+' '+result.calendar_draft.meeting_time+' · משך פנימי '+result.calendar_draft.duration_min+' דקות');
                    exact.type='button';
                    exact.onclick=async()=>{
                      exact.disabled=true;
                      const response=await API.ownerOpportunityResponse({action:'calendar',approval_id:transportApproval,
                        provider_message_id:result.inbound_provider_message_id,calendar_digest:result.calendar_digest,confirm_calendar:true});
                      add(responsePanel,'p',response.data?.status==='calendar_verified'?'רישום הפגישה ביומן אומת. לא נשלחה הודעה ללקוח.':
                        'הרישום ביומן טרם אומת; אין לראות בכך אישור פגישה ביומן.');
                    };
                  }
                }
                if(!result.inbound_provider_message_id || !transportApproval) return;
                const input={approval_id:transportApproval,provider_message_id:result.inbound_provider_message_id};
                if(!result.canonical_reply_review_verified) {
                  const reviewReply=add(responsePanel,'button','בדוק ושייך תשובה חתומה');reviewReply.type='button';
                  reviewReply.onclick=async()=>{
                    reviewReply.disabled=true;
                    const reply=await API.ownerOpportunityResponse({...input,action:'review'});
                    add(responsePanel,'p',reply.data?.review_event_readback_verified?'אסמכתה אומתה; רענן לאחר בקרת ההחלטה.':
                      'נדרש בירור אסמכתה; לא נשלחה פנייה.');
                    transportMode='status';transportButton.textContent='בדוק סטטוס בלבד';
                  };
                } else if(result.draft_suggestion) {
                  const edit=add(responsePanel,'textarea');edit.value=result.draft_suggestion;edit.rows=4;
                  const draftReply=add(responsePanel,'button','הכן טיוטת תשובה לאישור');draftReply.type='button';
                  draftReply.onclick=async()=>{
                    draftReply.disabled=true;
                    const reply=await API.ownerOpportunityResponse({...input,action:'draft',draft_body:edit.value});
                    add(responsePanel,'p',reply.data?.status==='draft_ready'?'טיוטת תשובה מוכנה במסך אישורים; לא נשלחה הודעה.':
                      'הטיוטה לא אומתה; לא נשלחה הודעה.');
                  };
                }
              };
              const transportButton=add(draft,'button','בדוק סטטוס פנייה');
              transportButton.type='button';
              const formatTransport=result=> {
                if(result.status==='accepted') return result.delivery_verified?'הודעה נמסרה לפי אסמכתה חתומה.':'ההודעה התקבלה אצל Meta; מסירה טרם אומתה.';
                if(result.status==='provider_failed') return 'התקבלה אסמכתת כשל במסירה. אין לשלוח שוב.';
                if(result.status==='provider_rejected') return 'הספק דחה את הפנייה. אין לשלוח שוב.';
                if(result.status==='outcome_unverified' || result.status==='transport_approved_without_attempt') return 'תוצאת השליחה לא אומתה. בדוק אסמכתה בלבד, ללא ניסיון חוזר.';
                if(result.status==='draft_only') return 'טיוטה מאושרת בלבד, לא נשלחה.';
                if(result.status==='draft_superseded') return 'טיוטה זו הוחלפה. יש לעיין בטיוטה המעודכנת.';
                if(result.status==='no_draft_approval') return 'אין עדיין אישור טיוטה.';
                return 'ממתין לאימות: '+(result.reason || 'לא אומתה תוצאה');
              };
              let transportMode='opportunity_status';
              transportButton.onclick=async()=> {
                transportButton.disabled=true;
                const common={event_id:candidate.event_id || eventId, opportunity_id:candidate.opportunity_id,
                  approval_id:transportApproval, consent_provider_message_id:transportPreview?.transport_details?.consent?.provider_message_id || ''};
                let payload;
                if(transportMode==='send') payload={...common,action:'send',
                  transport_digest:transportPreview.transport_digest,confirm_send:true};
                else if(transportMode==='preview') payload={...common,action:'preview'};
                else if(transportMode==='opportunity_status') payload={action:'opportunity_status',opportunity_id:candidate.opportunity_id};
                else payload={action:transportMode,approval_id:transportApproval};
                const attempted=transportMode==='send';
                const response=await API.ownerOpportunityOutreachTransport(payload);
                const result=response.data || {};
                if(result.approval_id) transportApproval=result.approval_id;
                if(result.status==='draft_superseded' && result.current_approval_id) transportApproval=result.current_approval_id;
                if(result.status==='first_contact_transport_preview' && !attempted) {
                  transportPreview=result;
                  transportMode='send';
                  transportStatus.textContent='אומתו הסכמה ספציפית ותבנית Meta; יעד '+result.transport_details.recipient+' · '+result.transport_details.template.name+' · '+result.transport_details.draft_body;
                  transportButton.textContent='אשר ושלח את ההודעה המדויקת';
                } else {
                  transportStatus.textContent=formatTransport(result);
                  showResponse(result);
                  if(result.crm_note_status==='verified') transportStatus.textContent+=' התיעוד ב-CRM אומת.';
                  if(result.status==='draft_only' && !attempted) {
                    transportMode='preview';transportButton.textContent='בדוק מוכנות לשליחה';
                  } else if(['accepted','provider_failed','provider_rejected'].includes(result.status) && result.crm_note_status!=='verified') {
                    transportMode='reconcile';transportButton.textContent='אמת תיעוד ב-CRM';
                  } else if(transportApproval) {
                    transportMode='status';transportButton.textContent='בדוק סטטוס בלבד';
                  } else {
                    transportMode='opportunity_status';transportButton.textContent='בדוק סטטוס פנייה';
                  }
                  // After any attempted send or missing response, never retry the POST.
                  transportPreview=null;
                }
                transportButton.disabled=false;
              };
              review.onclick=async()=> {
                review.disabled=true;
                const result=await API.ownerOpportunityOutreachDraft({
                  event_id:candidate.event_id || eventId, opportunity_id:candidate.opportunity_id,
                  action:approvalDigest?'approve':'preview', ...(approvalDigest?{approval_digest:approvalDigest,...(supersedesDraft?{supersedes_approval_id:supersedesDraft}:{})}:{})});
                const data=result.data || {};
                if(data.status==='first_contact_preview_only') {
                  approvalDigest=data.approval_digest;
                  supersedesDraft=data.current_draft_approval_id || null;
                  reviewStatus.textContent='יעד CRM אומת; '+data.approval_details.recipient+' · אישור טיוטה בלבד, לא שליחה';
                  review.textContent=data.supersede_required?'אשר והחלף את הטיוטה הקודמת':'אשר את הטיוטה המדויקת';
                  review.disabled=false;
                } else if(data.status==='first_contact_draft_approval_recorded') {
                  reviewStatus.textContent='אישור טיוטה תועד. לא נשלחה הודעה.';
                  review.textContent='הטיוטה אושרה';
                  transportApproval=data.approval_id;
                  transportMode='preview';
                  transportButton.textContent='בדוק מוכנות לשליחה';
                } else {
                  approvalDigest=null;
                  supersedesDraft=null;
                  review.textContent='אמת יעד וטיוטה';
                  reviewStatus.textContent='ממתין לאימות: '+(data.reason || 'לא אומתה תוצאה');
                  review.disabled=false;
                }
              };
            }
            const source=add(row,'a',' מקור ');
            source.href=candidate.source_url; source.target='_blank'; source.rel='noopener noreferrer';
            const focus=add(row,'button','חפש עוד במקור');
            focus.type='button';
            focus.onclick=()=> {
              const axes={private_homes:'בתים פרטיים',residential_buildings:'בנייני מגורים',referral_partners:'שותפי הפניה'};
              // Existing chat and its authorization/receipt path, no new search endpoint.
              if (pending || send.disabled || !conversation) return;
              input.value='אתר הזדמנויות חדשות '+(axes[candidate.revenue_axis] || '')+' במקור '+new URL(candidate.source_url).hostname;
              if (desk.open) desk.close();
              composer.requestSubmit();
            };
            let action=candidate.phase1_decision==='REJECT'?'reopen':'reject';
            const reason=add(row,'input'); reason.placeholder='סיבה לדחייה'; reason.maxLength=300; reason.hidden=action==='reopen';
            const rejection=add(row,'p',candidate.rejection_reason || '');
            const reject=add(row,'button',action==='reopen'?'נדחה — פתח מחדש':'דחה');
            reject.type='button'; focus.hidden=action==='reopen';
            reject.onclick=async()=> {
              if(action==='reject' && !reason.value.trim()) { reason.focus();return; }
              reject.disabled=true;
              const response=await API.ownerOpportunityDecision({event_id:candidate.decision_event_id || candidate.event_id || eventId,
                opportunity_id:candidate.opportunity_id,action,...(action==='reject'?{reason:reason.value.trim()}: {})});
              reject.disabled=false;
              if (response.success) {
                const rejected=action==='reject';
                if(draft) {draft.remove();draft=null;}
                title.textContent=candidate.project_name+' · '+candidate.city+' · '+(rejected?'REJECT':'HOLD — נדרש אימות מחדש');
                rejection.textContent=response.data?.reason || (rejected?reason.value:'');
                row.dataset.search += rejected?' reject':' hold';
                action=rejected?'reopen':'reject';
                reject.textContent=rejected?'נדחה — פתח מחדש':'דחה';
                reason.hidden=rejected; reason.value='';focus.hidden=rejected;
              } else reject.textContent='לא אומת — נסה לבדוק';
            };
          }
          filter.oninput=()=> {
            for (const row of results.children) row.hidden=!row.dataset.search.includes(filter.value.toLowerCase());
          };
    }
    function dayAgenda(data) {
      const cal=data.calendar || {};
      add(body,'h3','יומן היום');
      if (cal.status!=='read_ok') add(body,'p','יומן חי לא אומת — אין מסקנה שאין פגישות.');
      else if (!cal.events?.length) add(body,'p','אין אירועים ביומן המאומת להיום.');
      else for (const event of cal.events) {
        const format=value=>event.all_day?value:new Date(value).toLocaleTimeString('he-IL',{timeZone:'Asia/Jerusalem',hour:'2-digit',minute:'2-digit'});
        add(body,'p',format(event.start)+' – '+format(event.end)+' · '+event.title,'deskTile');
      }
      add(body,'h3','משימות פנימיות — אינן אירועי יומן');
      if (['blocked','partial'].includes(data.stage2_followup_projection?.status))
        add(body,'p','קריאת מעקב שלב 2 לא אומתה במלואה — אין להסיק שאין משימות או תגובות.');

      for (const [key,label] of [['today','היום'],['overdue','באיחור'],['new','חדשות ללא מועד'],['pending','ממתינות']]) {
        const items=data.tasks?.[key] || [];
        const panel=add(body,'details');
        add(panel,'summary',label+' ('+items.length+')');
        if (key==='today' || key==='overdue') panel.open=true;
        for (const item of items) {
          const row=add(panel,'p',item.subject+' · '+(item.due_date || 'ללא מועד')+' · '+item.owner);
          add(row,'small',item.next_action);
        }
      }
    }
    function dailyManagement(data, scoped=false) {
      const r = scoped ? data.project_prospecting_result : data.daily_management_result;
      add(body,'h3',scoped?'תוצאת איתור יזום בפרויקט':'תוצאת הריצה האוטונומית');
      const budget=scoped?null:data.pilot_budget;
      const renderGuard=(guard,title)=>{
        if (guard?.status==='verified_guard_ledger') {
          const usd=n=>Number.isInteger(n)?'$'+(n/1000000).toFixed(2):'לא ידוע';
          const n=value=>Number.isInteger(value)?value:'לא ידוע';
          const reasons={request_count_limit:'מכסת בקשות כוללת',research_count_limit:'מכסת בקשות מחקר',guarded_amount_limit:'אין יתרה מספקת לשריון בקשת מחקר'};
          const blocked=guard.research_admission_blockers || (guard.research_admission_blocker?[guard.research_admission_blocker]:[]);
          add(body,'small',title+': '+usd(guard.guarded_micro_usd)+' מתוך '+usd(guard.guard_limit_micro_usd)
            +' · יתרת שריון '+usd(guard.remaining_guard_micro_usd)
            +' · שמור ללא מדידה '+usd(guard.unsettled_hold_micro_usd)
            +' · אומדן מקבלות '+usd(guard.settled_guard_estimate_micro_usd)
            +' · בקשות '+n(guard.reservations)+'/'+n(guard.request_limit)+' · בקשות מחקר '+n(guard.research_reservations)+'/'+n(guard.research_request_limit)
            +' · לא חיוב מאומת'+(blocked.length?' · חסם: '+blocked.map(k=>reasons[k]||'לא אומת').join(' / '):''));
        } else if (guard?.status==='blocked') add(body,'small',title+': קריאה חסומה — '+guard.reason);
      };
      renderGuard(budget,'מנגנון תקציב נוכחי');
      if (!r) { add(body,'p','אין ראיה זמינה לריצת הבוקר.'); return; }
      const names={private_homes:'בתים פרטיים',residential_buildings:'בנייני מגורים',referral_partners:'שותפי הפניה'};
      const labels={not_recorded:'לא נשמרה תוצאה',receipt_unavailable:'קריאת תוצאת הריצה חסומה',
        analyzed:'ניתוח נשמר',review_required:'דורש בדיקה',blocked:'חסום',retry:'ממתין להתאוששות',
        processing:'בתהליך',screened_read_only:'סינון פנימי בוצע',research_blocked:'המחקר נחסם', direct_sources_discovered:'נמצאה ראיה חדשה במקור ישיר; טעונה קידום', revalidated_sources_new_discovery_blocked:'מקורות קודמים אומתו מחדש; איתור חדש חסום',
        direct_sources_checked_no_qualified:'נבדקה דגימת מקורות; אין ראיה כשירה בדגימה',direct_scan_partial_no_qualified:'סריקה חלקית — אין מסקנה על היעדר הזדמנויות',focused_no_new_material_evidence:'לא נמצאה ראיה חדשה או משתנה בסריקה שבוצעה',focused_receipt_reused_no_new_scan:'תוצאה קודמת כבר נבדקה; לא נסרק שוב',focused_scan_partial:'סריקת מקור חלקית — אין מסקנה על כלל המקור',focused_source_unavailable:'המקור לא היה נגיש',not_searched_in_this_batch:'לא נסרק באצווה זו',not_verified:'לא אומת',not_applicable:'לא נדרש'};
      const label=x=>labels[x] || x || 'לא אומת';
      add(body,'p',r.slot+' · '+label(r.status)+' · '+(r.qa_passed?'בקרת ניתוח אומתה':'בקרת ניתוח לא אומתה'),'deskNote');
      add(body,'small','מחקר: '+label(r.research_status)+(r.research_reason?' · '+label(r.research_reason):''));
      renderGuard(r.pilot_guard_before_research,'קבלת שריון לפני מחקר');
      renderGuard(r.pilot_guard_after_research,'קבלת שריון אחרי מחקר (אומדן מאוחר)');
      for (const [axis,name] of Object.entries(names)) {
        const item=r.axes?.[axis] || {};
        const count=Number.isInteger(item.candidate_count)?' · '+item.candidate_count+' מועמדויות':'';
        add(body,'p',name+': '+label(item.status)+count+(item.reason?' · '+item.reason:''));
        if(Number.isInteger(item.direct_attempt_count) || Number.isInteger(item.remaining_url_count))
          add(body,'small','ניסיונות מקור ישיר: '+(item.direct_attempt_count??'לא ידוע')+' · כתובות שטרם נבדקו: '+(item.remaining_url_count??'לא ידוע'));
        if(Number.isInteger(item.observed_tool_calls)) add(body,'small','קריאות כלי שתועדו: '+item.observed_tool_calls+' (לא חיוב)');
        for(const record of item.alum_tender_coverage || []) add(body,'small','ALUM: '+record.counts.listed_cards+' נבדקו · '+record.counts.outside_areas+' מחוץ לאזור · מסמכים רשמיים לא אומתו');
      }
      if (r.verified_open_rfqs!=null) add(body,'p','בקשות מחיר פתוחות שאומתו: '+r.verified_open_rfqs);
      if (r.verified_new_leads!=null) add(body,'p','לידים חדשים שאומתו: '+r.verified_new_leads);
      if (r.writeback_status || r.model_status)
        add(body,'small','עדכון מקור: '+label(r.writeback_status)+' · מומחי AI: '+label(r.model_status)+(r.model_reason?' · '+r.model_reason:''));
      if (r.reason) add(body,'small','חסם מתועד: '+r.reason);
      if (r.candidates?.length) {
        // New scoped evidence supersedes a matching candidate card only; keep
        // each run's axis coverage and audit labels independently visible.
        const scopedIds=new Set((data.project_prospecting_result?.candidates || []).map(c=>c.opportunity_id).filter(Boolean));
        const rows=scoped?r.candidates:r.candidates.filter(c=>!scopedIds.has(c.opportunity_id));
        if (rows.length) candidateCards(body,rows,r.event_id);
      }
      if (r.source_performance) {
        const source=add(body,'details');
        add(source,'summary','מדידת מקורות');
        for (const entry of r.source_performance.current_source_funnel || []) {
          add(source,'p',entry.source+' · '+(names[entry.axis]||entry.axis)+' · '+entry.screened+' נבדקו · '+entry.internal_review_ready+' לבירור');
        }
        add(source,'small','המרה ורווח ממומש לפי מקור: לא אומתו; אין להסיק מכמות מועמדויות.');
      }
      add(body,'small','תוצאה שמורה במנוע בלבד; אין כאן הרצה חדשה או הוכחת עסקה, גבייה או רווח.');
    }
    function showDesk(data, section) {
      generation++;
      body.replaceChildren();
      for (const b of nav.children) b.setAttribute('aria-pressed', String(b.textContent === section));
      const c=data.counts;
      const metrics = (...keys) => cards(keys.map(k => {
        const m=data.metrics[k]; return [m.label,m.value,m.ref];
      }));
      add(body,'small','קריאה מה־CRM · '+(data.date || 'תאריך לא ידוע')+' · דיווחי מקור ללא אימות חשבונאי או ייעוץ AI');
      add(body,'small','תאריך לוח המדדים בנפרד ממועד הקריאה · '+(data.reported_date || 'לא אומת'));
      if (section === 'הנהלה') {
        add(body,'h3','מה דורש טיפול היום');
        add(body,'p',data.action,'deskNote');
        dayAgenda(data);
        dailyManagement(data);
        if (data.project_prospecting_result) dailyManagement(data,true);
        if (data.general_subscription_reviews?.length) {
          const panel=add(body,'details');panel.open=true;
          add(panel,'summary','דיון מנכ״ל ומומחי מנוי');
          for(const item of data.general_subscription_reviews) {
            add(panel,'p',item.question || item.scope);
            add(panel,'small','מומחים: '+(item.roles?.initial || []).join(', '));
            if(item.status==='awaiting_subscription_review')
              add(panel,'small','ממתין לתוצרי מומחים, תגובות עמיתים, מנכ״ל ובקרת QA — טרם בוצע דיון.');
            else {
              add(panel,'small','עדות מאומתת של מתאם המנוי; לא אימות ספק עצמאי, ללא ביצוע חיצוני.');
              if(item.review?.passed) add(panel,'p',item.review.ceo_advice);
              else add(panel,'p','הביקורת לא אישרה את ההמלצה: '+(item.review?.qa_reason || 'לא אומת'));
            }
          }
        }
        if (data.rejected_opportunities?.length) { const history=add(body,'details'); add(history,'summary','מועמדויות שנדחו — פתיחה מחדש'); candidateCards(history,data.rejected_opportunities,null); }
        add(body,'small','מדדי יעד, כספים וגבייה בלשונית כספים.');
      }
      if (section === 'מכירות' || section === 'הנהלה') {
        const pipeline=section === 'הנהלה' ? add(body,'details') : body;
        if (section === 'הנהלה') add(pipeline,'summary','פירוט הצבר ומועדי המעקב');
        add(pipeline,'h3','מעקב אחר '+c.active_unclosed_records+' רשומות שאינן סגורות');
        const stages=Object.entries(data.pipeline || {});
        if (stages.length) cards(stages, pipeline);
        else add(pipeline,'small','חלוקה לפי סטטוס לא אומתה.');
        add(pipeline,'h3','מועדים ואיכות הנתונים');
        for (const [key,label] of [['dated_overdue','עבר המועד'],['dated_due_today','להיום'],['missing_next_action','ללא פעולה'],['missing_followup_date','ללא מועד']]) {
          const row=add(pipeline,'label',label+' · '+c[key]);
          const bar=add(row,'progress'); bar.max=Math.max(1,c.active_unclosed_records); bar.value=c[key];
        }
        add(pipeline,'small','הקבוצות עשויות לחפוף. מועד פנימי אינו התחייבות ללקוח.');
      }
      if (section === 'שיווק ואסטרטגיה') {
        cards([['יכולת ביצוע',data.capacity],['רשומות שאינן סגורות',c.active_unclosed_records]]);
        add(body,'p',data.marketing,'deskNote');
        const sources=Object.entries(data.channels || {});
        if (sources.length) {
          add(body,'h3','רשומות לפי מקור · לא המרות');
          const total=sources.reduce((n,row)=>n+row[1],0);
          for (const [label,value] of sources) {
            const row=add(body,'label',label+' · '+value);
            const bar=add(row,'progress'); bar.max=Math.max(1,total); bar.value=value;
          }
        }
        add(body,'h3','ניסוי מוצע'); add(body,'p',data.experiment);
        add(body,'h3','איך נמדוד'); add(body,'p',data.measure);
        add(body,'h3','טיוטה לבדיקה בלבד'); add(body,'p',data.draft);
      }
      if (section === 'כספים') {
        metrics('contracts','revenue','collected','expected_collection','actual_profit','target_gap');
        scenario();
      }
      if (section === 'הנדסה ורכש') {
        add(body,'h3',data.capacity);
        add(body,'p','יש לוודא כשירות לכל סדרה בנפרד. חזרו לשיחה ובחרו מפרט לבדיקת קובץ, או בקשו בדיקת פערי מפרט לפי שם הפרויקט.');
        add(body,'h3','טיוטה לבירור מול מפעל חלופי');
        add(body,'p','האם אתם מייצרים את הסדרה שבמפרט המצורף? נבקש אסמכתה להתאמה ומחיר לכל פתח לפי כמות, מידות, חלוקה, גוון, זיגוג, תריס ורשת. נא לפרט בנפרד מדידה, התקנה, הובלה, חריגים, הנחה ותוקף, מע״מ, אחריות, זמינות ותנאי תשלום.','deskNote');
      }
      departmentResults(section, body);
      if (departmentRoles[section]) {
        const ask=add(body,'button','שאל את המחלקה'); ask.type='button';
        ask.onclick=()=>{
          if (pending || input.disabled || input.value.trim()) return;
          desk.close();
          input.value='למחלקת '+section+': ';
          input.focus();
        };
        ask.disabled=Boolean(pending || input.value.trim());
      }
      desk.scrollTop=0;
    }
    document.getElementById('deskClose').onclick = () => desk.close();
    desk.onclose = () => { generation++; nav.replaceChildren(); body.replaceChildren(); };
    openDesk.onclick = async () => {
      if (desk.open || !conversation) return;
      const token=++generation;
      desk.showModal(); body.textContent='בודק נתונים ומקור מדיניות…';
      const res=await API.ownerOverview();
      if (!desk.open || generation!==token) return;
      if (res._status===401) { desk.close(); needLogin(); return; }
      if (!res.success || !res.data?.counts) { body.textContent=res.error || 'הנתונים לא אומתו'; return; }
      for (const name of ['הנהלה','מכירות','שיווק ואסטרטגיה','כספים','הנדסה ורכש','ביצוע','לשכה וידע']) {
        const button=add(nav,'button',name); button.type='button';
        button.onclick=()=>showDesk(res.data,name);
      }
      const replies=add(nav,'button','אישורי תשובות'); replies.type='button'; replies.onclick=replyApprovals;
      showDesk(res.data,'הנהלה');
    };
    const storageKey = 'ashbel_owner_conversation';
    let conversation = '', pending = null;
    try { conversation = sessionStorage.getItem(storageKey) || ''; } catch (_) {}
    function remember(id) {
      conversation = id;
      try { if (id) sessionStorage.setItem(storageKey, id); else sessionStorage.removeItem(storageKey); } catch (_) {}
    }
    function busy(value) { openDesk.disabled = attach.disabled = fileInput.disabled = send.disabled = reset.disabled = logout.disabled = input.disabled = value; }
    function bubble(text, owner = false) {
      const item = document.createElement('p');
      item.className = 'business-chat-message' + (owner ? ' owner' : '');
      item.textContent = text;
      thread.appendChild(item);
      thread.scrollTop = thread.scrollHeight;
      return item;
    }
    function showEvidence(evidence) {
      latestEvidence = evidence || null;
      if (!evidence || !(evidence.spec_revision || evidence.document_sha256)) return;
      const details = document.createElement('details');
      details.className = 'chat-evidence';
      const title = document.createElement('summary');
      title.textContent = evidence.model_status === 'specialist_advice_qa_verified'
        ? 'מקורות ומומחים — הייעוץ עבר בקרת איכות' : 'מקורות ומצב הבקרה';
      details.append(title);
      add(details,'p','מקור העסק: '+(evidence.as_of || 'מועד לא אומת')+' · גרסת אפיון: '+(evidence.spec_revision || 'לא אומתה'));
      const runs = Array.isArray(evidence.runs) ? evidence.runs : [];
      const verified = new Set();
      for (const run of runs) {
        for (const specialist of run.specialists || []) {
          if (run.model_qa === true && run.source_and_role_assurance === true && specialist.department_result) {
            verified.add(roleNames[specialist.role] || specialist.role);
          }
        }
      }
      add(details,'p',verified.size ? 'מומחים עם תוצר מאומת: '+Array.from(verified).join(', ') : 'אין תוצר מומחים מאומת בתשובה זו.');
      for (const run of runs) {
        if (run.qa_status === 'provider_checked' && !run.model_qa) {
          const why=[run.qa_reason,run.ceo_draft_reason].filter(x=>typeof x==='string' && x).join(' · ');
          add(details,'p','בקרת האיכות לא אישרה המלצה מלאה'+(why ? ': '+why : '.'));
        }
        const research=run.public_opportunity_research;
        if (research?.reason==='focused_receipt_reused_no_new_scan') add(details,'p','תוצאת המקור כבר נבדקה היום; לא בוצעה סריקה חדשה.');
        if (research?.reason==='focused_no_new_material_evidence') add(details,'p','לא נמצאה ראיה חדשה או משתנה בסריקה שבוצעה.');
        if (research?.reason==='focused_scan_partial') add(details,'p','הסריקה חלקית; אין מסקנה על כלל המקור.');
        if (research?.revenue_axis_coverage) {
          const list=add(details,'ul');
          const labels={private_homes:'בתים פרטיים',residential_buildings:'בנייני מגורים',referral_partners:'שותפי הפניה'};
          for (const [axis,label] of Object.entries(labels)) {
            const item=research.revenue_axis_coverage[axis];
            if (!item) continue;
            const status=item.status==='research_blocked' ? 'המחקר נחסם או לא הושלם; אין מסקנה על היעדר הזדמנויות' :
              item.status==='structured_source_scanned' ? item.candidate_count+' מועמדויות במאגר ציבורי; פתיחות, כפילות והרשאה טרם אומתו' :
              item.status==='direct_sources_discovered' ? 'נמצאה ראיה חדשה במקור ישיר; לא ליד מאומת' :
              item.status==='revalidated_sources_new_discovery_blocked' ? 'מקורות קודמים אומתו מחדש; איתור חדש חסום' :
              item.status==='not_searched_in_this_batch' ? 'טרם נסרק באצווה זו' :
              item.candidate_count ? item.candidate_count+' מועמדויות לבירור, לא לידים מאומתים' : 'לא נמצאה ראיה מתאימה באצווה';
            add(list,'li',label+': '+status);
          }
        }
        if (Array.isArray(research?.candidates) && research.candidates.length) {
          candidateCards(details,research.candidates,run.event_id);
        }
      }
      if (typeof evidence.project_audit_detail === 'string') {
        const project=add(details,'details');
        add(project,'summary','פירוט בדיקת המפרט והפערים');
        add(project,'pre',evidence.project_audit_detail);
      }
      if (typeof evidence.ceo_evidence_appendix === 'string') {
        const decision=add(details,'details');
        add(decision,'summary','אסמכתאות להמלצת המנכ״ל');
        add(decision,'pre',evidence.ceo_evidence_appendix);
      }
      const technical=add(details,'details');
      add(technical,'summary','אסמכתאות טכניות מלאות');
      const raw=add(technical,'pre');
      raw.textContent=JSON.stringify(evidence,null,2);
      thread.appendChild(details);
    }
    function render(turns) {
      latestEvidence = null;
      thread.replaceChildren();
      if (!turns.length) bubble('מה תרצה לקדם היום?');
      for (const turn of turns) { bubble(turn.user, true); bubble(turn.assistant); showEvidence(turn.evidence); }
    }
    function needLogin() {
      remember(''); pending = null; latestEvidence = null; thread.replaceChildren();
      document.getElementById('businessChat').hidden = true;
      _setupApiModal('החיבור פג. התחבר מחדש.');
    }
    async function openNew() {
      busy(true); status.textContent = 'פותח שיחה חדשה…';
      const res = await API.newConversation();
      if (res.success) {
        remember(res.data.conversation_id); pending = null; render([]); input.value = '';
        status.textContent = '';
      } else if (res._status === 401) needLogin();
      else status.textContent = res.error || 'לא ניתן לפתוח שיחה.';
      busy(false); input.focus();
    }
    reset.onclick = () => openNew();
    logout.onclick = async () => {
      busy(true);
      const res = await API.ownerLogout();
      if (res.success || res._status === 401) {
        remember(''); pending = null; latestEvidence = null; thread.replaceChildren();
        document.getElementById('businessChat').hidden = true;
        _setupApiModal('');
      } else status.textContent = res.error || 'ההתנתקות לא אומתה.';
      busy(false);
    };

    async function reviewFile() {
      const active = pending;
      busy(true);
      status.textContent = 'בודק את המסמך לקריאה בלבד…';
      const res = await API.ownerDocument(conversation, active.file, active.id);
      if (res._status === 401) needLogin();
      else if (res._status === 404) {
        status.textContent = res.error || 'השיחה פגה; אל תשלח שוב לפני אימות הפעולה הקודמת.';
      } else if (res.network || res._status === 409) {
        status.textContent = 'התוצאה טרם התקבלה. לחץ שוב על מפרט לבדיקת אותה בקשה.';
      } else {
        bubble(res.data?.message || res.error || 'המסמך לא אומת.');
        showEvidence(res.data?.evidence);
        pending = null;
        status.textContent = '';
      }
      busy(false);
    }
    attach.onclick = () => {
      if (!conversation || attach.disabled) return;
      if (pending?.file) return reviewFile();
      if (!pending) fileInput.click();
    };
    fileInput.onchange = () => {
      const file = fileInput.files[0];
      fileInput.value = '';
      if (!file || pending || !conversation) return;
      if (!file.size || file.size > 5242880) {
        status.textContent = 'נדרש קובץ עד 5MB.';
        return;
      }
      pending = { file, id: crypto.randomUUID() };
      bubble('בדיקת מפרט · ' + file.name, true);
      return reviewFile();
    };
    composer.onsubmit = async event => {
      event.preventDefault();
      const message = input.value.trim();
      if (!message || !conversation || send.disabled) return;
      if (pending && pending.message !== message) {
        status.textContent = 'יש לבדוק קודם את תוצאת ההודעה הקודמת. אל תשלח תוכן שונה עם אותו מזהה.';
        return;
      }
      if (!pending) {
        pending = { message, id: crypto.randomUUID() };
        bubble(message, true);
      }
      busy(true);
      status.textContent = 'המנכ״ל בודק מקורות ומפעיל את הכלים הנדרשים…';
      const res = await API.ownerMessage(conversation, pending.message, pending.id);
      if (res.success && res.data?.message) {
        bubble(res.data.message); showEvidence(res.data.evidence);
        pending = null; input.value = ''; status.textContent = '';
      } else if (res._status === 401) needLogin();
      else if (res._status === 404) {
        status.textContent = res.error || 'השיחה פגה; אל תשלח שוב לפני אימות הפעולה הקודמת.';
      } else if (res.network || res._status === 409) {
        // Keep the same request ID for a lost transport response.
        status.textContent = res.error || 'התגובה לא התקבלה. אפשר לבדוק שוב את אותה הודעה.';
      } else {
        bubble(res.error || 'תוצאת הפעולה לא אומתה.');
        pending = null; input.value = ''; status.textContent = '';
      }
      busy(false); input.focus();
    };
    input.onkeydown = event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing
          && !window.matchMedia('(pointer: coarse)').matches) {
        event.preventDefault(); composer.requestSubmit();
      }
    };
    busy(true);
    if (conversation) {
      const res = await API.conversation(conversation);
      if (res.success) {
        render(res.data.turns || []);
        status.textContent = res.data.pending
          ? 'פעולה קודמת עדיין בבדיקה. אל תשלח אותה מחדש; רענן כדי לבדוק אם התקבלה תוצאה.' : '';
        busy(false);
        return;
      }
      if (res._status === 401) { needLogin(); busy(false); return; }
      // An expired/unknown conversation must not silently become an empty
      // one. Preserve the visible warning and require explicit "new chat".
      status.textContent = res.error || 'השיחה אינה זמינה. בדוק שאין פעולה קודמת לא מאומתת לפני פתיחת שיחה חדשה.';
      busy(false);
      if (res._status === 404) input.disabled = attach.disabled = send.disabled = true;
      return;
    }
    await openNew();
  }

  // ── Command bar ───────────────────────────────────────────────────────────
  function _initCmdBar() {
    const input  = document.getElementById('shCmdInput');
    const btn    = document.getElementById('shCmdRun');
    const bell   = document.getElementById('shBell');
    if (!input) return;

    async function _run() {
      if (btn.disabled) return;
      const cmd = input.value.trim();
      if (!cmd) return;
      btn.disabled    = true;
      btn.textContent = '⏳';
      _showCmdResult('loading', 'מעבד פקודה...');

      try {
        const res = await API.command(cmd);
        const d   = res.data || {};
        const msg = d.message || (res.success ? 'בוצע' : (res.error || 'שגיאה'));
        _showCmdResult(res.success ? 'ok' : 'err', msg);
        if (res.success) {
          input.value = '';
          // Refresh the current tab surface and today strip
          _refreshTodayStrip();
          if (typeof Console !== 'undefined') Console.reload(_tab);
        }
      } catch (e) {
        _showCmdResult('err', `שגיאה: ${e.message || e}`);
      } finally {
        btn.disabled    = false;
        btn.textContent = '↵';
      }
    }

    btn.addEventListener('click', () => _run());
    input.addEventListener('keydown', e => { if (e.key === 'Enter') _run(); });
    bell.addEventListener('click', () => switchTab('approvals'));

    // Expose runChip for quick-command chips
    window._shellRunCmd = _run;
  }

  async function runChip(cmd) {
    const input = document.getElementById('shCmdInput');
    if (!input) return;
    input.value = cmd;
    input.focus();
    if (window._shellRunCmd) window._shellRunCmd();
  }

  function _showCmdResult(type, msg) {
    const bar   = document.getElementById('cmdResultBar');
    const icon  = document.getElementById('cmdResultIcon');
    const text  = document.getElementById('cmdResultText');
    icon.textContent = type === 'loading' ? '⏳' : type === 'ok' ? '✅' : '❌';
    text.textContent = msg;
    bar.className    = `cmd-result-bar cmd-result-${type}`;
  }

  function closeCmdResult() {
    const bar = document.getElementById('cmdResultBar');
    if (bar) bar.className = 'cmd-result-bar hidden';
  }

  // ── Today strip ───────────────────────────────────────────────────────────
  async function _refreshTodayStrip() {
    if (!API.hasKey()) return;
    try {
      const [leadsRes, appRes, planRes] = await Promise.all([
        API.leads({ limit: 200 }),
        API.approvals(),
        API.dailyPlan().catch(() => ({ success: false })),
      ]);

      const leads      = leadsRes.success ? (leadsRes.data?.leads || []) : [];
      const approvals  = appRes.success   ? (appRes.data?.approvals || []).filter(a => a.status === 'pending') : [];
      const pipeline   = planRes.success  ? (planRes.data?.pipeline_value || 0) : 0;

      const newLeads     = leads.filter(l => l.status === 'new').length;
      const manualQueue  = leads.filter(l =>
        ['hot','contacted','new'].includes(l.status) &&
        (l.score || l.priority_score || 0) >= 40
      ).length;
      const followupDue = leads.filter(l =>
        l.status === 'contacted' || l.status === 'hot'
      ).length;

      _tsSet('tsNewLeadsVal',  newLeads  || '0');
      _tsSet('tsApprovalsVal', approvals.length || '0');
      _tsSet('tsManualVal',    manualQueue || '0');
      _tsSet('tsFollowupVal',  followupDue || '0');
      _tsSet('tsPipelineVal',  pipeline ? '₪' + Math.round(pipeline / 1000) + 'K' : '—');

      _refreshBell(approvals.length);
    } catch (_) {}
  }

  function _tsSet(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  }

  async function _refreshBell(count) {
    if (count === undefined) {
      try {
        const res = await API.approvals();
        count = res.success ? (res.data?.approvals || []).filter(a => a.status === 'pending').length : 0;
      } catch (_) { count = 0; }
    }
    const badge = document.getElementById('shBellBadge');
    const bnBadge = document.getElementById('bnBadge');
    if (badge) {
      badge.textContent = count;
      badge.classList.toggle('hidden', count === 0);
    }
    if (bnBadge) {
      bnBadge.textContent = count;
      bnBadge.classList.toggle('hidden', count === 0);
    }
  }

  // ── Tab routing ───────────────────────────────────────────────────────────
  function switchTab(tabId) {
    _tab = tabId;
    // Update tab buttons
    document.querySelectorAll('.wt').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.tab === tabId);
    });
    // Update bottom nav
    document.querySelectorAll('.bn-item[data-tab]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.tab === tabId);
    });
    // Render work pane
    if (typeof Console !== 'undefined') {
      Console.render(tabId);
    }
  }

  function currentTab() { return _tab; }

  // ── Intel rail ────────────────────────────────────────────────────────────
  async function _loadIntelRail() {
    if (!API.hasKey()) return;
    await Promise.all([
      _loadIntelAgents(),
      _loadIntelLearning(),
      _loadTelegramActivity(),
      _loadIntelChannels(),
      _loadSystemChanges(),
    ]);
  }

  async function _loadIntelAgents() {
    const elDesktop = document.getElementById('irAgents');
    const elMobile  = document.getElementById('isAgents');
    try {
      const res   = await API.tasks({ limit: 6 });
      const tasks = res.success ? (res.data?.tasks || []) : [];
      const html  = tasks.length
        ? tasks.slice(0, 5).map(t => `
          <div class="ir-item">
            <span class="ir-item-icon">${_taskIcon(t.status)}</span>
            <div class="ir-item-text">
              <div class="ir-item-title">${t.action || t.task_type || '—'}</div>
              <div class="ir-item-sub">${t.status || '—'}</div>
            </div>
          </div>`).join('')
        : '<div class="ir-empty">אין פעילות אחרונה</div>';
      if (elDesktop) elDesktop.innerHTML = html;
      if (elMobile)  elMobile.innerHTML  = html;
    } catch (_) {}
  }

  async function _loadIntelLearning() {
    const elDesktop = document.getElementById('irLearning');
    const elMobile  = document.getElementById('isLearning');
    try {
      const [snapRes, queueRes] = await Promise.all([
        API.get('/learning/snapshot').catch(() => ({ success: false })),
        API.get('/daily_revenue_queue').catch(() => ({ success: false })),
      ]);
      const snap = snapRes.snapshot || snapRes.data?.snapshot || {};
      const rows = [];
      // CEO top action
      const queue = queueRes.data?.queue || queueRes.queue || [];
      if (queue.length) {
        const top = queue[0];
        rows.push(`<div class="ir-item" style="border-right:3px solid var(--green);padding-right:6px">
          <span class="ir-item-icon">⭐</span>
          <div class="ir-item-text">
            <div class="ir-item-title" style="color:var(--green)">עשה עכשיו: ${top.lead_name || top.name || '—'}</div>
            <div class="ir-item-sub">${top.reason || top.action || 'ליד עם עדיפות גבוהה'}</div>
          </div>
        </div>`);
      }
      const ov = snap.model_overrides || {};
      if (Object.keys(ov).length)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">🔀</span><div class="ir-item-text"><div class="ir-item-title">מודל מותאם</div><div class="ir-item-sub">${Object.keys(ov).join(', ')}</div></div></div>`);
      const conv = snap.conversion?.hot;
      if (conv?.rate != null)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">🔥</span><div class="ir-item-text"><div class="ir-item-title">המרה חמה</div><div class="ir-item-sub">${Math.round(conv.rate * 100)}% (${conv.total || 0})</div></div></div>`);
      const html = rows.length ? rows.join('') : '<div class="ir-empty">אין נתוני למידה עדיין</div>';
      if (elDesktop) elDesktop.innerHTML = html;
      if (elMobile)  elMobile.innerHTML  = html;
    } catch (_) {}
  }

  async function _loadIntelChannels() {
    const elDesktop = document.getElementById('irChannels');
    const elMobile  = document.getElementById('isChannels');
    try {
      const res      = await API.get('/channels/status');
      const channels = res.data?.channels || res.channels || [];
      const html = channels.slice(0, 5).map(ch => {
        const st = ch.status || 'unknown';
        const cls = st === 'active' ? 'ir-ch-active' : st === 'readiness' ? 'ir-ch-ready' : 'ir-ch-blocked';
        return `<div class="ir-item ir-channel">
          <span class="${cls} ir-ch-dot"></span>
          <div class="ir-item-text">
            <div class="ir-item-title">${ch.channel || '—'}</div>
            <div class="ir-item-sub">${st === 'active' ? 'פעיל' : st === 'readiness' ? 'מוכן ידני' : 'ממתין credentials'}</div>
          </div>
        </div>`;
      }).join('') || '<div class="ir-empty">—</div>';
      if (elDesktop) elDesktop.innerHTML = html;
      if (elMobile)  elMobile.innerHTML  = html;
    } catch (_) {}
  }

  async function _loadTelegramActivity() {
    const elDesktop = document.getElementById('irTelegram');
    const elMobile  = document.getElementById('isTelegram');
    try {
      const res   = await API.get('/admin/usage');
      const usage = res.data || {};
      const rows  = [];
      if (usage.total_actions != null)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">⚡</span><div class="ir-item-text"><div class="ir-item-title">פעולות סה"כ</div><div class="ir-item-sub">${usage.total_actions} היום</div></div></div>`);
      if (usage.approvals_resolved != null)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">✓</span><div class="ir-item-text"><div class="ir-item-title">אישורים טופלו</div><div class="ir-item-sub">${usage.approvals_resolved} היום</div></div></div>`);
      const outCh = Object.keys(usage.outreach || {});
      if (outCh.length)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">📤</span><div class="ir-item-text"><div class="ir-item-title">פנייה יצאה</div><div class="ir-item-sub">${outCh.join(', ')}</div></div></div>`);
      const actTypes = Object.keys(usage.activities || {});
      if (actTypes.length)
        rows.push(`<div class="ir-item"><span class="ir-item-icon">📞</span><div class="ir-item-text"><div class="ir-item-title">פעילות CRM</div><div class="ir-item-sub">${actTypes.join(', ')}</div></div></div>`);
      const html = rows.length ? rows.join('') : '<div class="ir-empty">אין פעילות טלגרם היום</div>';
      if (elDesktop) elDesktop.innerHTML = html;
      if (elMobile)  elMobile.innerHTML  = html;
    } catch (_) {}
  }

  async function _loadSystemChanges() {
    const elDesktop = document.getElementById('irChanges');
    const elMobile  = document.getElementById('isChanges');
    if (!elDesktop && !elMobile) return;
    try {
      const res     = await API.get('/system/pending_changes');
      const changes = res.data?.pending_changes || res.pending_changes || [];
      const html = changes.length
        ? changes.slice(0, 3).map(c => `
          <div class="ir-item">
            <span class="ir-item-icon">⚙</span>
            <div class="ir-item-text">
              <div class="ir-item-title">${c.change_type || c.request?.slice(0,40) || 'שינוי מערכת'}</div>
              <div class="ir-item-sub">ממתין לאישור</div>
            </div>
          </div>`).join('')
        : '<div class="ir-empty">אין שינויי מערכת ממתינים</div>';
      if (elDesktop) elDesktop.innerHTML = html;
      if (elMobile)  elMobile.innerHTML  = html;
    } catch (_) {}
  }

  function _taskIcon(status) {
    return { running:'⚙', completed:'✓', failed:'✗', created:'○' }[status] || '·';
  }

  // ── Mobile intel sheet ────────────────────────────────────────────────────
  function toggleIntelSheet() {
    _intelOpen = !_intelOpen;
    const sheet = document.getElementById('intelSheet');
    const btn   = document.getElementById('bnIntel');
    if (sheet) sheet.classList.toggle('hidden', !_intelOpen);
    if (btn)   btn.classList.toggle('active', _intelOpen);
    if (_intelOpen) _loadIntelRail();
  }

  function closeIntelSheet() {
    _intelOpen = false;
    document.getElementById('intelSheet')?.classList.add('hidden');
    document.getElementById('bnIntel')?.classList.remove('active');
  }

  // Expose strip refresh for external callers (DraftModal, Console post-approve)
  function refreshTodayStrip() { return _refreshTodayStrip(); }

  return { init, switchTab, currentTab, closeCmdResult, toggleIntelSheet, closeIntelSheet, refreshTodayStrip, runChip };
})();

document.addEventListener('DOMContentLoaded', Shell.init);

