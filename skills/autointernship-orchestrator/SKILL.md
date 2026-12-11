---
name: autointernship-orchestrator
description: >-
  Run the full AutoInternshipAI daily internship search and application preparation pipeline
  in classic (default) or optional agentic multi-agent mode (discover, verify, filter, score,
  rank, tailor resumes and cover letters, prepare answers, update tracker, and present for approval).
  Use when the user says "Run my daily internship search", "Run my daily internship search in agentic mode",
  "Prepare applications for my shortlisted jobs", or asks to run the end-to-end AutoInternshipAI pipeline.
---

# AutoInternship Orchestrator

Coordinates AutoInternshipAI via `$env:AUTOINTERN_HOME` (or your local checkout directory). Classic deterministic mode stays the default and automatic fallback.

## Steps
1. Choose mode:
   - Classic default (`classic`):
     `powershell -File ./scripts/run.ps1 daily --mode classic`
   - Optional Multi-Agent LangGraph mode (`agentic`, degrades automatically to classic on error/budget exhaustion):
     `powershell -File ./scripts/run.ps1 daily --mode agentic`
   - Full orchestrator top-N preparation:
     `powershell -File ./scripts/run.ps1 orchestrate --top 10`
2. Review the generated report in `output/YYYY-MM-DD/daily_report_YYYY-MM-DD.md` and `tracker.xlsx`.
3. Never submit applications, tick consent boxes, sign forms, or send emails automatically; stop for user decision on every human gate.

## References & Resources
- Pipeline contract: [references/pipeline.md](./references/pipeline.md)
- Default parameters: [resources/defaults.json](./resources/defaults.json)
