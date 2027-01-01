> **Technical reference only (2026-12-30).** Not a policy, plan, enablement claim or authoritative runtime status. Verify actual code, current production SHA and live owner decisions; obsolete provider, scope, branch and phase examples below are illustrative history only. Do not follow obsolete commands or activate any additional provider/channel.

# Lead Data Folder Discipline

Real lead files must stay local and must not be committed.

Use these local folders under `data/`, which is already ignored by Git:

- `data/raw_leads` for original operator files.
- `data/samples` for synthetic sample files only.
- `data/processed` for local processed copies.
- `data/import_reports` for local exported import reports.

The application import endpoint is dry-run by default. A commit requires an approved `import_commit` approval and never sends customer outreach.
