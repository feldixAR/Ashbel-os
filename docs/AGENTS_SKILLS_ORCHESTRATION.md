> **Technical reference only (2026-12-30).** Not a policy, plan, enablement claim or authoritative runtime status. Verify actual code, current production SHA and live owner decisions; obsolete provider, scope, branch and phase examples below are illustrative history only. Do not follow obsolete commands or activate any additional provider/channel.

# AshbelOS — Agents, Skills & Orchestration

> Technical reference, not business authority. The live governing specification and current CRM/pricing records control business decisions. Historical inventory/acceptance examples dated 2026-12-15; the active acceptance matrix is maintained only in Issue #10. Sections describing legacy dispatch are not production proof.

---

## Architecture

```
User Goal / Input
      ↓
Intent Parser (orchestration/intent_parser.py)
      ↓
Orchestrator (orchestration/orchestrator.py)
      ↓
Task Manager (orchestration/task_manager.py)  ← parallel_dispatch() for compound tasks
      ↓
Executor (_HANDLERS dict in services/execution/executor.py)
      ↓
Agents (agents/departments/**) → Skills (skills/**) → Engines (engines/**)
      ↓
Storage (PostgreSQL) + Memory (MemoryStore) + Events (EventBus)
```

---

## Agent Registry

Location: `agents/base/agent_registry.py`
Bootstrap: `agent_registry.bootstrap()` registers 14 named built-ins plus 11 native deterministic department experts, a separate generic fallback, and attempts DB-backed dynamic loading. Count is static source inventory, not a live runtime count.

### Built-in registry inventory (legacy task labels are illustrative; exact routes use can_handle)

| Agent | Department | Task Types / Actions | File |
|-------|-----------|---------------------|------|
| LeadAcquisitionAgent | sales | acquisition/* | `agents/departments/sales/lead_acquisition_agent.py` |
| LeadQualifierAgent | sales | qualification/* | `agents/departments/sales/lead_qualifier.py` |
| MessagingAgent | sales | messaging/* | `agents/departments/sales/messaging_agent.py` |
| FollowUpAgent | sales | followup/*, outreach/followup_queue | `agents/departments/sales/followup_agent.py` |
| ChannelStrategyAgent | sales | channel/* | `agents/departments/sales/channel_strategy_agent.py` |
| MarketingStrategyAgent | sales | marketing/* | `agents/departments/sales/marketing_strategy_agent.py` |
| CEOAgent | executive | strategy/*, revenue/*, agent_build/* | `agents/departments/executive/ceo_agent.py` |
| ChiefOfStaffAgent | executive | executive/* | `agents/departments/executive/chief_of_staff_agent.py` |
| ReportingAgent | executive | reporting/* | `agents/departments/executive/reporting_agent.py` |
| SEOAgent | executive | seo/* | `agents/departments/executive/seo_agent.py` |
| BuildManagerAgent | executive | development/* | `agents/departments/executive/build_manager_agent.py` |
| CodeBuilderAgent | executive | code_build/* | `agents/departments/executive/code_builder_agent.py` |
| ExecutiveAssistantAgent | executive | assistant/* | `agents/departments/executive/executive_assistant_agent.py` |
| GitHubWriterAgent | executive | github/* | `agents/departments/executive/github_writer_agent.py` |
| GenericTaskAgent | generic | fallback | `agents/departments/generic/task_agent.py` |

**Not built-in registrations:** `MaintenanceAgent` and `SalesAssistantAgent` files exist. The former appends to legacy CLAUDE.md and attempts Telegram send; the latter returns received only, not completed work. Do not enable either merely to inflate counts. Use verified maintenance/health and actual sales workflows, with explicit approval boundaries. GenericTaskAgent is a fallback, not an accepted domain result.

**Native business event roles:** sales, engineering, procurement, pricing, operations, finance, marketing, strategy, pmo, knowledge, auditor. These run real deterministic functions, not LLM agents. Model specialists use the existing opt-in route (sales/engineering/procurement/pricing/operations/finance/marketing/strategy/pmo/knowledge), at most two relevant roles plus independent model QA per eligible event. Selection follows live priority item or explicitly requested role, not a fixed first-two list. No new provider spend, no outreach, no permission changes by default. A quote event invokes sales, engineering, procurement, pricing, operations, finance, strategy, pmo and knowledge; daily portfolio starts with sales/finance/pmo/knowledge and adds relevant supplier-chain/delivery and marketing-hold checks. Independent native audit must reject incomplete required coverage. Not-run and blocked roles must be explicit.

### Agent Contract (mandatory fields)
Every agent must:
- Set `agent_id`, `name`, `department`, `version` class attributes
- Implement `can_handle(task_type, action) -> bool` — deterministic, no I/O
- Implement `execute(task) -> ExecutionResult` — must never raise
- Catch all exceptions internally, return `ExecutionResult(success=False, ...)` on failure
- Log at INFO level on start, ERROR on failure
- Support `_local_compute()` override to avoid AI calls when possible

---

## Agent Contracts

### CEOAgent — Strategic Orchestrator
**Role:** Accepts high-level business goals. Decomposes into subtasks. Dispatches specialist agents in parallel. Aggregates outputs. Sends for approval when needed.
**Inputs:** business goal, command string, context
**Outputs:** unified strategic summary, approval requests, task dispatch results
**Key actions:** `complex_reasoning`, `compound_analysis`, `revenue_insights`, `bottleneck_analysis`, `next_best_action`
**Skills:** `revenue_engine`, `learning_engine`, parallel_dispatch
**Approval gate:** any execution (outreach, system change) requires approval
**Audit:** logs to `ActivityModel` on every compound execution

### LeadAcquisitionAgent
**Role:** Discovers, processes, deduplicates, enriches, and scores leads from any source.
**Inputs:** goal string, signals list, document content, inbound contact
**Outputs:** work_queue (scored leads), discovery_plan, recommended_source
**Key actions:** `discover_leads`, `process_inbound`, `parse_document`, `lead_ops_queue`
**Skills:** `source_discovery`, `lead_intelligence`, `document_intelligence`
**Limits:** does not send outreach; hands off to MessagingAgent/FollowUpAgent

### FollowUpAgent
**Role:** Manages follow-up scheduling, queue, and batch draft generation.
**Inputs:** lead_id, days_ahead, batch limit
**Outputs:** follow-up queue, scheduled activity log, batch drafts
**Key actions:** `followup_queue`, `schedule_followup`, `batch_followup`
**Skills:** `outreach_intelligence`, `learning_skills.get_best_template()`
**Learning hook:** always uses `get_best_template("follow_up", segment, channel)` before falling back to default

### ChannelStrategyAgent
**Role:** Selects best outreach channel for a lead based on profile, segment, history, and learning data.
**Inputs:** lead dict, business profile
**Outputs:** recommended_channel, channel_status (active/readiness/blocked), alternative channels
**Key actions:** `select_channel`, `channel_status`
**Skills:** `outreach_intelligence.choose_channel()`, `learning_skills`, `services/channels/channel_router.py`
**Rules:** always returns manual_send as fallback; respects channel readiness status

### MarketingStrategyAgent
**Role:** Generates marketing recommendations, campaign ideas, content calendar, seasonal offers.
**Inputs:** business profile, learning signals, competitor context
**Outputs:** weekly recommendations, campaign drafts, content calendar
**Key actions:** `weekly_recommendations`, `campaign_draft`, `marketing_analysis`
**Skills:** `engines/marketing_engine.py`, business profile context

### SEOAgent
**Role:** Analyzes business website, detects gaps, generates SEO content.
**Inputs:** site_url (from business profile), target keywords, existing pages
**Outputs:** gap analysis, content recommendations, city pages, blog posts, meta tags
**Key actions:** `analyze_website`, `generate_seo_content`, `seo_report`
**Skills:** `engines/seo_engine.py`, `skills/website_growth.py`
**Readiness:** generates content; actual website updates blocked until CMS credentials

### ReportingAgent
**Role:** Generates daily, weekly, performance, and KPI reports.
**Inputs:** date range, report type
**Outputs:** formatted report text, KPI dict
**Key actions:** `generate_report`, `daily_summary`, `weekly_report`, `performance_report`, `kpi_snapshot`

### MessagingAgent
**Role:** Drafts, previews, and routes outreach messages through the approval flow.
**Inputs:** lead_id, channel, template_type, context
**Outputs:** draft message, approval request
**Key actions:** `draft_message`, `draft_meeting`, routing through approval gate

---

## Skills Inventory

Location: `skills/`

| Module | Key Functions | Used By |
|--------|--------------|---------|
| `source_discovery.py` | `discover_sources()`, `rank_sources()` | lead_acquisition_engine |
| `lead_intelligence.py` | `score_lead()`, `enrich_lead()`, `next_action()` | orchestrator, executor |
| `outreach_intelligence.py` | `draft_first_contact()`, `draft_followup()`, `choose_channel()` | lead_ops/draft, briefing |
| `israeli_context.py` | `classify_segment()`, `get_local_channels()` | discovery, outreach |
| `workflow_skills.py` | `build_workflow()`, `select_next_step()` | task_manager |
| `learning_skills.py` | `record_template_outcome()`, `get_best_template()`, `promote_model()` | approvals, agents |
| `document_intelligence.py` | `parse_document()`, `classify_records()` | intake route |
| `website_growth.py` | `analyze_website()`, `suggest_content()` | seo engine |

---

## Channel Services

Location: `services/channels/`

| Module | Role | Status |
|--------|------|--------|
| `channel_base.py` | Base class, ChannelResult dataclass | Active |
| `channel_router.py` | Routes to correct channel, returns status | Active |
| `manual_send.py` | Generates manual send instructions + copy link | Active (full) |
| `email_channel.py` | Email draft, MIME build, preview | Readiness only — needs SMTP credentials |
| `whatsapp_readiness.py` | WhatsApp deep link + draft | Readiness only — needs Meta credentials |
| `meta_readiness.py` | Facebook/Instagram content draft | Readiness only — needs Meta Business credentials |
| `linkedin_readiness.py` | LinkedIn compliant content draft | Readiness only — needs LinkedIn API credentials |

---

## Orchestration Dispatch Flow

### Goal → Capability Selection

```
POST /api/command {"command": "..."}
  → intent_parser.parse_intent(command)
  → orchestrator.dispatch(intent, context)
  → task_manager.create_task(type, action, payload)
  → executor._HANDLERS[action](task)  OR  agent_registry.find(type, action).execute(task)
  → result stored in tasks table
```

### Parallel Compound Dispatch (CEOAgent)

```
compound_analysis command
  → CEOAgent._compound_analysis(task)
  → parallel_dispatch([revenue_insights, bottleneck_analysis, next_best_action])
  → merge results → unified output
```

### Channel Dispatch Flow

```
Draft outreach
  → channel_router.select(lead, profile)  → channel + status
  → channel.draft(lead, message)          → ChannelResult
  → if status == readiness_only:
      manual_send.generate_instructions() → operator sends manually
  → approval gate → audit log
```


## Business acceptance matrix — existing Issue #10

Purpose: prove the business moves from opportunity to profitable, cash-safe completion within the owner's half-day and without startup capital. Target 100,000 ILS monthly business profit before personal tax around 10 May 2027; interim proven mechanism by 15 February 2027. Targets are not forecasts. No new CRM, price list, lead queue or scheduler. Use the live owner rules and verify current restrictions at execution; use isolated fixtures or existing authorized internal changes. No real test customers, sends, purchases, permissions or paid calls.

| ID | Workflow and roles | Required observable outcome |
|---|---|---|
| B01 | CEO/knowledge/PMO: owner free-language update inside the existing Asif ChatGPT project, time/date/version | Read authoritative docs and all populated CRM/queue/dashboard ranges; compare prior persisted source; one event, owner intent, actual role selection and trace, no duplicate. |
| B02 | Acquisition, qualifier, market/channel/SEO, strategy | Existing candidates deduplicated, permissions and active hold checked; new sourcing only if allowed; distinct building/contractor opportunities incl. 30–200 units without arbitrary size cap; no outreach or synthetic live leads. Return zero verified when appropriate with evidence. |
| B03 | Sales, follow-up, messaging, PMO, customer success | Hot/owed call before cold outreach; preserve refusal/wait/closed states; prepare relevant draft internally; simulated response updates same record once; reevaluate priority and calendar without silently changing agreed or past dates. |
| B04 | Documents, engineering, pricing, procurement, operations, QA | Extract every real opening, compare source images/measurements/spec, compute full price and existing quote template; include all quantities, exclusions and VAT; missing cost not zero. Verify three independent comparable supplier quotes and visual QA; no release with contradictory measures. |
| B05 | Supplier procurement, installer qualification, strategy, operations | Compare all three delivery routes on equivalent scope/verified costs; documentary capacity, measurement responsibility, transport, installation, warranty, availability; no commitment if missing. |
| B06 | Finance, receivables/cashflow, CEO | Proposal, signed contract, earned revenue, paid money and actual profit separated; full pre-VAT costs, VAT timing, obligations & dates, 13-week cash flow, including intra-week payment ordering and reserve at each debit, no negative financing gap; compute 100k target gap only on verified financial inputs, scenarios clearly labelled. |
| B07 | Contracts, delivery, measurement, warranty/customer success, QA | Internal draft scope, exclusions, milestones, warranty; no production before measured signed dimensions and approved spec; payment checkpoints before supplier obligation; completion/defect handling and actual final collection evidence. |
| B08 | Full management, reporting, independent performance review | Bounded source snapshot, hot return before supplier prep before marketing; selected real role outputs with evidence, independent audit, max 3 owner actions, internal business action with exact readback and stable replay ID; existing active morning task in the original ChatGPT project conversation only; deprecated tasks stay disabled, no second schedule (time alone does not identify the task). If project attachment cannot be verified, B08 is BLOCKED even when a manual or scheduled report succeeds. |
| B09 | Calendar/PMO + knowledge | Find existing event by lead ID/link/name, reconcile instead of duplicating, color 2, one popup, no invitees, readback; no silent rescheduling, old dates preserved. |
| B10 | Development/maintenance/security | Build/lint/affected regression then final CI incl. PostgreSQL; runtime failure/restart/replay, source unavailable/stale, role missing, write/readback mismatch, denied external/financial action, bounded provider usage; block completion on failure. |
| B11 | Project-chat integration and independent backend | Primary acceptance is free-language owner conversation and follow-up in the existing ChatGPT project, using verified direct tools and relevant department action/readback/QA. Separately prove an authenticated project-to-AshbelOS invocation, live backend role/QA trace and real authorized result; do not infer it from direct ChatGPT tool use. Legacy dashboard/Telegram are optional secondary channels, not owner acceptance prerequisites. Budget remains default off until authorized. |

**Release evidence:** For each case record source revision, commit, event ID/trace ID, role/capability, actual output, measured usage if available, result (PASS/FAIL/BLOCKED/not run), readback, independent QA, and remaining gap in Issue #10. No list of names, fixture test, local PDF, CI or HTTP 200 establishes production business acceptance. Existing deterministic primitives are tested before adding any independent agent. Cases involving real provider calls, authenticated live standalone calendar, and scheduled project attachment remain blocked until independently verified. Staging tests never write synthetic customer records to live CRM. Keep PR draft until existing release gates pass.

**Implementation coverage of this patch (not production acceptance):** regression for quote routing, management supplier-chain/marketing pause/owed return, auditor rejection of omitted role, model-role eligibility and two-call budget, plus synthetic 13-week finance-gate scenarios (same weekly closes; delayed advance creates intra-week 16,000 ILS deficit). Scenario coverage never establishes real cash availability or authority to commit. Detailed business cases B01–B11 remain test obligations, not claims of completed end-to-end work.


**Project-first acceptance clarification (15 Dec 2026):** Keep the same B01–B11 obligations and existing source of truth. User-style cases in the project: "what now?", "who should I call?", "what about Hiba?", closed lead and explicit override, report a call result (only a real authorized report or isolated fixture), receive a changed specification, missing source, cashflow timing, and replay. Verify current records, business decisions and actual readbacks; never create fake leads or imply actual customer contact. Direct ChatGPT connector/department/QA execution can pass the project work-path case without proving hosted orchestration. A scheduled success requires an observed run AND verified original project binding; a manual inline run is not scheduled acceptance. Record both boundaries in Issue #10; do not require API key entry by the owner for normal project use or develop another dashboard. Backend invocation and scheduled integration remain separate open gates until demonstrated.
