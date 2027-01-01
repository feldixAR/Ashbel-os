/**
 * api.js — all HTTP calls to AshbalOS API.
 * Every function returns { success, data, error }.
 * No fetch call exists anywhere else in the UI.
 */

const API = (() => {
  const BASE    = '/api';
  // Legacy operator console keeps its key in RAM only. Browser owner chat
  // exchanges the supplied key for a HttpOnly server session.
  let legacyKey = '', csrf = '';
  try {
    for (const key of ['ashbal_api_key', 'ashbal_api_key_r', 'api_key', 'ashbelos_business_chat_event']) {
      localStorage.removeItem(key);
      sessionStorage.removeItem(key);
    }
  } catch (_) {}

  async function request(method, path, body = null, loginKey = '') {
    try {
      const headers = { 'Content-Type': 'application/json' };
      if (loginKey || legacyKey) headers['X-API-Key'] = loginKey || legacyKey;
      if (csrf) headers['X-Ashbel-CSRF'] = csrf;
      const opts = { method, headers, credentials: 'same-origin', cache: 'no-store' };
      if (body instanceof FormData) {
        delete headers['Content-Type'];
        opts.body = body;
      } else if (body !== null) opts.body = JSON.stringify(body);
      const res = await fetch(BASE + path, opts);
      const json = await res.json();
      if (!res.ok) json._status = res.status;
      return json;
    } catch (e) {
      return { success: false, error: 'החיבור לשרת לא אומת.', network: true };
    }
  }

  async function session(method, loginKey = '') {
    const res = await request(method, '/owner/session', null, loginKey);
    if (res.success && method !== 'DELETE') csrf = res.data.csrf;
    if ((res.success && method === 'DELETE') || res._status === 401) csrf = '';
    return res;
  }

  return {
    _getKey: () => legacyKey,
    setKey(key) { legacyKey = key; },
    clearKey() { legacyKey = ''; },
    hasKey() { return !!legacyKey; },
    isRemembered() { return false; },
    ownerOpportunityOutreachTransport: data => request('POST', '/owner/opportunity-outreach-transport', data),
    ownerOpportunityRegistration: data => request('POST', '/owner/opportunity-registration', data),
    ownerOpportunityResponse: data => request('POST', '/owner/opportunity-response', data),
    ownerOpportunityOutreachDraft: data => request('POST', '/owner/opportunity-outreach-draft', data),
    ownerOpportunityDecision: data => request('POST', '/owner/opportunity-decision', data),
    ownerOverview: () => request('GET', '/owner/overview'),
    ownerReplyApprovals: () => request('GET', '/owner/reply-approvals'),
    ownerReplyApproval: (id, data) => request('POST', '/owner/reply-approvals/' + encodeURIComponent(id), data),
    ownerSession: () => session('GET'),
    ownerLogin: key => session('POST', key),
    ownerLogout: () => session('DELETE'),
    newConversation: () => request('POST', '/owner/conversations', {}),
    conversation: id => request('GET', '/owner/conversations/' + encodeURIComponent(id)),
    ownerDocument: (id, file, requestId) => {
      const data = new FormData();
      data.append('document', file);
      data.append('request_id', requestId);
      return request('POST', '/owner/conversations/' + encodeURIComponent(id) + '/messages', data);
    },
    ownerMessage: (id, message, requestId) => request('POST',
      '/owner/conversations/' + encodeURIComponent(id) + '/messages',
      { message, request_id: requestId }),

    // Admin
    adminStatus: () => request('GET', '/admin/status'),
    adminUsage:  () => request('GET', '/admin/usage'),

    // Generic helpers used by panels
    get:  (path)        => request('GET',  path),
    post: (path, body)  => request('POST', path, body),

    // System
    health:  ()     => request('GET', '/health'),
    status:  ()     => request('GET', '/status'),
    systemQa: ()    => request('GET', '/system/qa'),

    // Command — two endpoints (legacy + new)
    command: (cmd, mode, previousEventId, pendingMessage) => request('POST', '/command',
      { command: cmd, mode, previous_event_id: previousEventId, pending_message: pendingMessage }),

    // Leads
    leads:   (params = {}) => {
      const qs = new URLSearchParams(params).toString();
      return request('GET', '/leads' + (qs ? '?' + qs : ''));
    },
    createLead:  (data)    => request('POST', '/leads', data),
    updateLead:  (id, data)=> request('PATCH', `/leads/${id}`, data),

    // Agents
    agents:  (dept)  => {
      const qs = dept ? '?department=' + dept : '';
      return request('GET', '/agents' + qs);
    },

    // Tasks
    tasks:   (params = {}) => {
      const qs = typeof params === 'string' ? `?status=${params}` : new URLSearchParams(params).toString();
      return request('GET', `/tasks${qs ? '?' + qs : ''}`);
    },
    task:    (id) => request('GET', `/tasks/${id}`),

    // Approvals
    approvals:       ()          => request('GET', '/approvals'),
    approvalHistory: (limit=50)  => request('GET', `/approvals/history?limit=${limit}`),
    approve:         (id, note)  => request('POST', `/approvals/${id}`, { action: 'approve', note }),
    deny:            (id, note)  => request('POST', `/approvals/${id}`, { action: 'deny',    note }),
    approvalCreate:  (data)      => request('POST', '/approvals/create', data),

    // Reports
    dailyReport:      ()          => request('GET', '/reports/daily'),
    analyticsLearning:()          => request('GET', '/analytics/daily-learning'),
    analyticsMetrics: (dimType)   => dimType
      ? request('GET', `/analytics/metrics/${dimType}`)
      : request('GET', '/analytics/metrics'),

    // ── CRM — Deals ──────────────────────────────────────────────────────────
    deals: (params = {}) => {
      const qs = new URLSearchParams(params).toString();
      return request('GET', '/crm/deals' + (qs ? '?' + qs : ''));
    },
    deal:            (id)         => request('GET',  `/crm/deals/${id}`),
    createDeal:      (data)       => request('POST', '/crm/deals', data),
    updateDeal:      (id, data)   => request('PUT',  `/crm/deals/${id}`, data),
    transitionStage: (dealId, stage, reason = '', changedBy = 'operator') =>
      request('POST', `/crm/deals/${dealId}/stage`, { stage, reason, changed_by: changedBy }),

    // ── CRM — Activities ─────────────────────────────────────────────────────
    logActivity: (leadId, data)  => request('POST', `/crm/leads/${leadId}/activities`, data),
    activities:  (leadId)        => request('GET',  `/crm/leads/${leadId}/activities`),

    // ── CRM — Timeline ───────────────────────────────────────────────────────
    timeline: (leadId, limit = 20) =>
      request('GET', `/crm/leads/${leadId}/timeline?limit=${limit}`),

    // ── CRM — Calendar ───────────────────────────────────────────────────────
    dailyPlan:    (budget = 240) => request('GET', `/crm/calendar/today?budget_minutes=${budget}`),
    weeklyCalendar: ()           => request('GET', '/crm/calendar/week'),
    createCalEvent: (data)       => request('POST', '/crm/calendar/events', data),

    // ── CRM — Lead Full Record View (Batch 7) ───────────────────────────────
    leadFull: (leadId) => request('GET', `/crm/leads/${leadId}/full`),

    // ── Dashboard Command Center (Batch 7) ───────────────────────────────────
    dashboardSummary: () => request('GET', '/dashboard/summary'),

    // ── Revenue Queue (Phase 11) ─────────────────────────────────────────────
    dailyRevenue: () => request('GET', '/daily_revenue_queue'),

    // ── Batch 8: Outreach & Execution ────────────────────────────────────────
    outreachQueue:     ()       => request('GET',  '/outreach/queue'),
    outreachFollowups: ()       => request('GET',  '/outreach/followups'),
    outreachSummary:   ()       => request('GET',  '/outreach/summary'),
    outreachPipeline:  ()       => request('GET',  '/outreach/pipeline'),
    executeOutreach:   (data)   => request('POST', '/outreach/execute', data),
    sendToLead:        (data)   => request('POST', '/outreach/send',    data),
    outreachLifecycle: (status) => request('GET',  `/outreach/lifecycle/${status}`),
    setOutreachStatus: (id, lifecycleStatus, notes = '') =>
      request('POST', `/outreach/${id}/status`, { lifecycle_status: lifecycleStatus, notes }),

    // ── Batch 8: Inbox ───────────────────────────────────────────────────────
    inbox: (params = {}) => {
      const qs = new URLSearchParams(params).toString();
      return request('GET', '/crm/inbox' + (qs ? '?' + qs : ''));
    },

    // ── Briefing ─────────────────────────────────────────────────────────────
    identifyCaller:  (phone)       => request('POST', '/briefing/identify', { phone }),
    customerSummary: (leadId)      => request('GET',  `/briefing/summary/${leadId}`),
    briefingContext: (leadId, n=5) => request('GET',  `/briefing/context/${leadId}?limit=${n}`),
    startCall:       (leadId, callId='') =>
      request('POST', '/briefing/call/start', { lead_id: leadId, call_id: callId }),
    // leadId passed as fallback for multi-worker Gunicorn (session may live on different worker)
    endCall: (callId, notes, outcome, durationSec = 0, performedBy = 'operator', leadId = '') =>
      request('POST', '/briefing/call/end',
        { call_id: callId, lead_id: leadId, notes, outcome,
          duration_sec: durationSec, performed_by: performedBy }),

    // ── SEO Engine ───────────────────────────────────────────────────────────
    seoMeta:   () => request('GET', '/seo/meta'),
    seoCities: () => request('GET', '/seo/cities'),
    seoBlog:   () => request('GET', '/seo/blog'),
    seoImages: () => request('GET', '/seo/images'),

    // ── Draft studio ─────────────────────────────────────────────────────────
    draftRefine: (body, instruction, lead = {}) =>
      request('POST', '/lead_ops/draft_refine', { body, instruction, lead }),

    intakeReports: () => request('GET', '/intake/reports'),
  };
})();
