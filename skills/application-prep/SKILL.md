---
name: application-prep
description: >-
  Generate tailored cover letters, answer application questions from the reusable answer bank, and
  autofill supported application forms via Playwright using a separate persistent browser profile,
  always stopping before Submit, consent checkboxes, signatures, CAPTCHAs, and logins. Use when the
  user says "Prepare applications for my shortlisted jobs" or asks to fill an application form.
---

# Application Prep & Browser Filler

Runs Agent 4 (Cover Letter & Answers) and Agent 5 (Playwright Application Automation) via `$env:AUTOINTERN_HOME`.

## Steps
1. Generate cover letter & answers: `powershell -File ./scripts/run.ps1 cover-letter --job-id <ID>`
2. Autofill form in Playwright (stops before Submit): `powershell -File ./scripts/run.ps1 fill --job-id <ID> --resume "<pdf>" --cover-letter "<pdf>"`
3. If `missing_info_questions` or `left_for_user` is non-empty, ask the user before proceeding. NEVER click Submit, tick consent/declaration boxes, sign, or bypass CAPTCHA/login.

## References & Resources
- Automation safety rules: [references/safety.md](./references/safety.md)
- Field mapping defaults: [resources/defaults.json](./resources/defaults.json)
