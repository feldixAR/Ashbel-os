# AshbelOS failure-mode technical reference

> Technical reference only; root AGENTS.md and the live governing specification control scope, acceptance and permissions. Historical details remain in Git, not active instructions.

The existing native system must fail closed for missing live sources, unauthorized actions and unverified business facts. Use current code and receipts to diagnose; continue independent deterministic work when safe.

| Failure | Required observable state and handling |
|---|---|
| OpenAI/provider/budget unavailable | Explicit blocked/unverified result, not zero opportunities or a successful model call; reuse authorized direct source reads and deterministic computation. No other provider or unauthorized spend. |
| CRM/pricing/spec source unavailable | Explicit source/version failure; permitted alternative read of the same source or bounded retry where authorized. No stale data presented as current. |
| PostgreSQL or scheduler coordination unavailable | Block uncertain writes/claims and preserve idempotency; read claim history and diagnose before any recovery; no automatic resets. |
| Channel missing credentials or unavailable | Retain internal draft/readiness where authorized, no actual send and no inferred delivery or permission. |
| External bridge unavailable | Existing native owner entry point continues for supported functions; no new scheduler or alternate system, no unauthorized provider fallback. |

Technical failure traces, independent QA and actual readback are needed to distinguish a recorded result from successful business execution. Historic failure-mode examples remain in Git at c812095be8aefb41751ef38bd2c7a85d9290e1b3.
