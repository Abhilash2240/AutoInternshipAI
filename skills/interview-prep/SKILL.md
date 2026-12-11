---
name: interview-prep
description: >-
  Generate company- and JD-specific interview preparation notes covering DSA, Python, SQL, backend,
  AI/ML, GenAI/agentic AI, project deep-dives from your verified projects, HR answers, and mock
  interviews. Use when the user says "Prepare me for this interview" or an application reaches Assessment/Interview.
---

# Interview Prep

Runs Agent 7 (Interview Preparation Agent) via `$env:AUTOINTERN_HOME`.

## Steps
1. Generate prep notes: `powershell -File ./scripts/run.ps1 interview-prep --app-code <APP0001>`
2. Review the generated `interview_prep.md` file in `applications/job_<id>_*/interview_prep.md`.
3. Offer a live interactive mock interview round based strictly on the candidate's real projects and JD topics.

## References & Resources
- Interview prep layout: [references/prep.md](./references/prep.md)
- Topic defaults: [resources/defaults.json](./references/defaults.json)
