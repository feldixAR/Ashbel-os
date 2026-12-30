> **Technical reference only (2026-12-30).** Not a policy, plan, enablement claim or authoritative runtime status. Verify actual code, current production SHA and live owner decisions; obsolete provider, scope, branch and phase examples below are illustrative history only. Do not follow obsolete commands or activate any additional provider/channel.

# AshbelOS — Agent Contracts

> Technical contract; business authority is the live governing specification and owner-approved current records. Root `AGENTS.md` governs development. The legacy Phase 21 examples below are not current activation evidence.

---

## Base Contract

Every agent extends `BaseAgent` and must implement:

```python
class MyAgent(BaseAgent):
    agent_id   = "builtin_my_agent_v1"   # unique, stable ID
    name       = "My Agent"
    department = "sales"                  # sales | executive | generic
    version    = 1

    def can_handle(self, task_type: str, action: str) -> bool:
        return task_type == "sales" and action == "my_action"

    def execute(self, task: TaskModel) -> ExecutionResult:
        ...
```

`agent_registry.py:bootstrap()` instantiates the listed built-ins and native department experts at startup; dynamic registrations, where available, are separate. The registry calls `can_handle()` to route tasks.

---

## Registered agents and role acceptance

Do not maintain a second registry table. The authoritative executable inventory is `agents/base/agent_registry.py` and `services/business_events/departments.py`. A class file, registered function, provider configuration or successful HTTP response is not a live model-agent trace. `MaintenanceAgent` and `SalesAssistantAgent` are legacy files, not built-in bootstrap registrations; do not activate them as-is. The fallback is not business acceptance.

---

## Execution Contract

1. `task_manager.dispatch(task)` owns the full lifecycle — start → execute → complete/fail
2. Orchestrator must NOT call `mark_completed` or `mark_failed` directly
3. `_HANDLERS` in `executor.py` is module-level, defined after all `_handle_*` functions
4. `OrchestratorResult` is a `@dataclass` — access `.message`, `.intent`, `.success` (not dict keys)

---

## Executor Handlers (_HANDLERS)

Handlers added through Phase 21:

| Handler | Added | Purpose |
|---------|-------|---------|
| `_handle_parse_document` | Phase 16 | base64 content → `document_intelligence.parse_document()` → `process_inbound()` per record |
| `_handle_preview_system_change` | Phase 16 | Classify change intent → preview payload → `ApprovalModel` entry → Telegram card |

Natural language system-change requests flow: `SYSTEM_CHANGE` intent → `_handle_preview_system_change` → pending approval → on approval: create `feat/system-change-{id}` branch, store execution plan in `MemoryStore` at `global.pending_change_{id}`.

---

## Intent → Task Mapping

| Intent | task_type | action | Since |
|--------|-----------|--------|-------|
| DISCOVER_LEADS | acquisition | discover_leads | Phase 12 |
| PROCESS_INBOUND | acquisition | process_inbound | Phase 12 |
| WEBSITE_ANALYSIS | acquisition | website_analysis | Phase 12 |
| LEAD_OPS_QUEUE | acquisition | lead_ops_queue | Phase 12 |
| DOCUMENT_UPLOAD | acquisition | parse_document | Phase 16 |
| SYSTEM_CHANGE | executive | preview_system_change | Phase 16 |

---

## Local-First Contract

Every agent must check `_local_compute(task)` before any AI call:

```python
local = self._local_compute(task)
if local:
    return local
result = self._ai_call(task_type, system_prompt, user_prompt, priority, use_cache)
```

`_local_compute()` returns `None` by default. Override to run pure Python checks (timing, quota, scoring). Empty signals → plan only (0 tokens).

---

## Token Routing Contract

OpenAI only within the approved pilot; no legacy Claude/Anthropic model routing. Use existing deterministic computation first and record actual model, receipt, measured and unknown usage. The exact authorization and limits are in AGENTS.md.

---

## Cost Logging Contract

After every AI call, flush cost to session log:

```python
cost_tracker.flush_to_session_log(self.agent_id)
```

Writes to `memory/sessions/YYYY-MM-DD.md`.

---

## Approval Boundary

All outreach drafts have `requires_approval: True`. No sensitive action may execute without:
1. An `ApprovalModel` record in the DB
2. Explicit `approve` action via `/api/approvals/<id>` (REST) or Telegram inline keyboard
3. ActivityModel log entry on resolution
4. `LEAD_OUTREACH_APPROVED` records draft approval only; `LEAD_OUTREACH_SENT` is reserved for confirmed delivery. Approval must preserve attempts, last_contact and follow-up state.

UI-initiated approvals use `POST /api/approvals/create` (Phase 21) — same approval model, same audit trail.

---

## Learning Hooks (Phase 17+)

`LeadAcquisitionAgent` fires learning hooks after key outcomes:
- `learning_skills.track_template_outcome(template_id, approved)` — on outreach approval/denial
- `learning_skills.track_source_strategy(source, outcome)` — on lead conversion
- `learning_skills.track_agent_metrics(agent_id, latency, success)` — on every execution

`api/routes/approvals.py` records template outcome on outreach approval.
`skills/lead_intelligence.py` reads `global.model_routing_overrides` to adjust scoring weights per segment.

---

## Adding a New Agent

1. Create `agents/departments/{dept}/{name}_agent.py`
2. Implement `can_handle()` and `execute()`
3. Register in `agents/base/agent_registry.py:bootstrap()`
4. Add `Intent` in `orchestration/intent_parser.py`
5. Add to `_INTENT_TASK_MAP` in `orchestration/orchestrator.py`
6. Run `PYTHONPATH=. python -m pytest tests/ -q` — all must pass
7. Commit
