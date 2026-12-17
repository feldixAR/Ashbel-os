/**
 * shell.js — AshbelOS Operating Console Shell
 * Manages: profile badge, command bar, today strip, tab routing, intel rail.
 */
const Shell = (() => {
  'use strict';

  let _tab     = 'leads';
  let _intelOpen = false;

  // ── Boot ──────────────────────────────────────────────────────────────────
  const legacy = new URLSearchParams(window.location.search).get('business') === '0';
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
    const storageKey = 'ashbel_owner_conversation';
    let conversation = '', pending = null;
    try { conversation = sessionStorage.getItem(storageKey) || ''; } catch (_) {}
    function remember(id) {
      conversation = id;
      try { if (id) sessionStorage.setItem(storageKey, id); else sessionStorage.removeItem(storageKey); } catch (_) {}
    }
    function busy(value) { attach.disabled = fileInput.disabled = send.disabled = reset.disabled = logout.disabled = input.disabled = value; }
    function bubble(text, owner = false) {
      const item = document.createElement('p');
      item.className = 'business-chat-message' + (owner ? ' owner' : '');
      item.textContent = text;
      thread.appendChild(item);
      thread.scrollTop = thread.scrollHeight;
      return item;
    }
    function showEvidence(evidence) {
      if (!evidence || !(evidence.spec_revision || evidence.document_sha256)) return;
      const details = document.createElement('details');
      details.className = 'chat-evidence';
      const title = document.createElement('summary');
      title.textContent = evidence.model_status === 'specialist_advice_qa_verified'
        ? 'מקורות ומומחים — הייעוץ עבר בקרת איכות' : 'מקורות ומצב הבקרה';
      const body = document.createElement('pre');
      body.textContent = JSON.stringify(evidence, null, 2);
      details.append(title, body);
      thread.appendChild(details);
    }
    function render(turns) {
      thread.replaceChildren();
      if (!turns.length) bubble('מה תרצה לקדם היום?');
      for (const turn of turns) { bubble(turn.user, true); bubble(turn.assistant); showEvidence(turn.evidence); }
    }
    function needLogin() {
      remember(''); pending = null; thread.replaceChildren();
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
        remember(''); pending = null; thread.replaceChildren();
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
      else if (res.network || res._status === 409) {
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
      else if (res.network || res._status === 409) {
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
      if (res._status !== 404) { status.textContent = res.error; busy(false); return; }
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
