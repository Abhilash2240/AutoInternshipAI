---
name: resume-tailoring
description: >-
  Tailor a strictly one-page, ATS-friendly LaTeX PDF resume from `profile/master_resume_facts.json` for
  SWE, Backend, Python, AI/ML, GenAI/Agentic AI, or Full Stack roles, with automated fact-checking.
  Use when the user says "Tailor my resume for this job" or asks to build role-track resumes.
---

# Resume Tailoring

Runs Agent 3 (Resume Tailoring Agent) via `$env:AUTOINTERN_HOME`.

## Steps
1. Build all 6 base tracks: `powershell -File ./scripts/run.ps1 resume --all-tracks`
2. Or tailor for a specific job ID: `powershell -File ./scripts/run.ps1 resume --job-id <ID>`
3. Verify the returned JSON confirms `pages: 1` and `fact_check.passed: true`. Never fabricate skills, projects, or metrics absent from `profile/master_resume_facts.json` and `profile/profile.json`.

## References & Resources
- Fact-check rules: [references/tailoring.md](./references/tailoring.md)
- Track definitions: [resources/defaults.json](./resources/defaults.json)
