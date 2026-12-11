---
name: internship-tracker
description: >-
  Show, update, and export the internship and job application tracker (SQLite + tracker.xlsx) with
  status tracking, duplicate detection, and follow-up dates. Use when the user says "Show my
  application tracker" or asks to update an application status.
---

# Internship Tracker

Runs Agent 6 (Internship and Job Tracker Agent) via `$env:AUTOINTERN_HOME`.

## Steps
1. View summary & export `tracker.xlsx`: `powershell -File ./scripts/run.ps1 tracker`
2. Update an application status: `powershell -File ./scripts/run.ps1 tracker --update APP0001 --status Interview`
3. Present status counts, top matches ready for review, and any follow-ups due.

## References & Resources
- Tracker schema & statuses: [references/tracker.md](./references/tracker.md)
- Status list: [resources/defaults.json](./references/defaults.json)
