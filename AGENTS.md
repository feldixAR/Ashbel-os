# AshbelOS — coding-agent entry point

Read this once at task start; read additional files only when needed.

## Authority and scope
- Work on the existing AshbelOS repository and active production branch confirmed from deployment metadata. Do not assume that the default branch is deployed. Use a focused branch, not a direct production push.
- For business decisions use the owner-approved **live** specification and relevant live CRM/pricing records (configured sources in the existing system); never substitute old chat, CLAUDE history or technical docs. If a source is unavailable, fail closed and say so. Do not duplicate the business sources, schedulers, queues, or CRM.
- [Issue #10](https://github.com/feldixAR/Ashbel-os/issues/10) is the technical continuation and acceptance record. Check its latest relevant evidence and the actual commit before repeating work.
- Preserve approval boundaries, no external customer/supplier actions or real test data without specific authorization. Never paste credentials into prompts, tests or logs.

## Read on demand — technical maps, not business policy
- Agent registry/contracts: `docs/AGENT.md`, `docs/AGENTS_SKILLS_ORCHESTRATION.md`, actual `agents/base/agent_registry.py`. A listed agent is not proof of a live model call.
- Token/runtime guidance: `docs/ashbelos-token-efficiency-policy.md`; verify actual routing, cache, logs and model calls in code.
- Integrations/deployment: relevant document in `docs/`, actual code, Railway metadata. Historical documents may be stale; live owner rules win.

## Execution with a usage budget
- One narrowly scoped task and acceptance test at a time. Inspect the diff and relevant files, not the archive, whole repository, lock files or full logs. Use deterministic scripts and existing CI before additional model reasoning. Default to one coding agent; escalate only when necessary. Prefer an economical model/settings when available.
- For a bug, reproduce once and add a regression test. During repair, run only affected tests: `python scripts/verify.py quick tests/test_example.py` (substitute real relevant path). Three failed repair attempts for the same root cause maximum; stop sooner for missing access, unsafe data, lack of progress or approaching usage limit. Capture the exact failure, changes, test evidence and next step in Issue #10 instead of repeating context.
- Before marking ready/merging: `python scripts/verify.py full --junitxml=test-results.xml` and existing PostgreSQL CI when applicable. The full gate is run once on the final candidate; after a fix repeat the affected gate and final full gate. Use CI artifacts, not repeated AI log analysis.
- E2E: run existing isolated runtime tests and check real responses/data; for UI changes test the actual interaction in a browser (not only screenshots). A live owner-workflow claim additionally requires live source/version, trace of relevant roles and QA, authorized write/readback, replay protection and actual end-to-end result. Mock tests, HTTP 200, a PR, and deployment status alone cannot establish this. Never test with real customer writes or production credentials.
- If a required check cannot run, report BLOCKED, not completed; do not merge/deploy or claim acceptance. A draft PR is only a review/CI vehicle, not approval or proof. No production change without the existing authorization and release checks.
- Final report: commit/PR, exact checks and results, unmet gate(s), measured usage if available, next smallest step. Do not invent usage, test counts, or successful operations.

## Production agent gates
- The existing scheduled management event uses the local Israel calendar date, a verified live policy revision, complete source coverage and persisted readback. Source version or range mismatch is a blocker; do not infer that unchanged CRM means no external activity.
- OpenAI specialist provider is optional: `ASHBEL_SPECIALIST_PROVIDER=openai`, separately configured `OPENAI_API_KEY`, `ASHBEL_OPENAI_SPECIALIST_MODEL`, `ASHBEL_OPENAI_QA_MODEL`. Never set paid API credentials or recurring provider calls without explicit authorization. Legacy Anthropic transport is disabled. The 28.12.2026 owner-approved OpenAI pilot is the sole exception: use the already staged project key, explicit ASHBEL_OPENAI_PILOT_ENABLED, fixed gpt-6-luna, existing PostgreSQL task reservation ledger (lifetime, no monthly reset), $4.75 conservative software ceiling under the $5 overall authorization, 300 requests and 40 web-search requests maximum. No additional credit/key, no fallback, no production deployment without consolidated owner approval. In tests use offline clients only. When the gate or budget is unavailable, expose blocked status and reuse bounded source-only reads. A ChatGPT connection is not a server API key.
- `ASHBEL_MANAGEMENT_AI_ENABLED` and `ASHBEL_MANAGEMENT_WRITEBACK_ENABLED` are separate, default-off rollout gates on the existing daily job. Maximum two selected specialists and one separate QA call; strict output validation, no retry/fallback spend, no external tools supplied to model. Preserve measured usage and actual model/provider response trace where supported. A deterministic QA pass is not proof of AI QA, and a verified internal reconciliation is not full business acceptance.
