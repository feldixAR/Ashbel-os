# AshbelOS deployment technical reference

> Technical reference only; root AGENTS.md and the live governing specification control scope, acceptance and permissions. Historical details remain in Git, not active instructions.

Production: https://ashbel-os-production.up.railway.app. Determine the active source branch, exact SHA, service and environment from Railway metadata. Do not assume the default branch, master or automatic deployment. The approved integrated-candidate acceptance and release rules in root AGENTS.md apply.

## Operational readback
- Existing configuration: inspect current Railway service metadata and railway.json. Verify pinned source SHA and intended diff before release; no secret, provider, permission, data or staged configuration change unless specifically authorized.
- Existing verification: targeted tests during repair, final `python scripts/verify.py full --junitxml=test-results.xml`, existing PostgreSQL integration and applicable browser checks. Distinguish hosted CI from equivalent local results and mark blocked gates.
- After deployment verify terminal SUCCESS, exact SHA, health (`GET /api/health`), authenticated owner workflow readback from actual sources and persisted events. Never infer business acceptance from health, UI, fixture or successful build.
- Rollback through existing Railway deployment only if necessary and authorized; verify previous exact successful SHA and actual service state. Do not push or force-push any other branch as an implicit rollback.
- Inspect actual database migrations and scheduler claim state; no manual production data/permission changes. Existing claims survive restarts and distinguish invocation from business completion. Do not automatically reset ambiguous claims, retry paid work or erase history.

Legacy commands and details remain in Git history at c812095be8aefb41751ef38bd2c7a85d9290e1b3; they are not current release instructions.
