# Security Policy

## Safety Model & Non-Negotiable Boundaries
AutoInternshipAI is designed around strict human-in-the-loop control:
- **No auto-submit:** No code or tool clicks Submit/Apply/Send, ticks consent/declaration boxes, signs forms, or fills EEO/diversity/salary-expectation fields.
- **No scraping of restricted sites or CAPTCHA bypass:** Only public ATS APIs, RSS feeds, and `robots.txt`-compliant pages are queried automatically.
- **Fact grounding & claim guard:** Generated resumes, cover letters, and outreach drafts are verified against your local `profile/master_resume_facts.json` and confirmed `profile/skills_self_assessed.json`.
- **CLI `--confirm` guard:** State-changing actions (`tracker --status Applied`, `outreach sent`, and Gmail draft creation) require `--confirm` and are blocked when omitted.
- **LaTeX escaping & `-no-shell-escape`:** Untrusted job text has dangerous TeX commands stripped and special characters escaped; `pdflatex` always runs with `-no-shell-escape`.

## Secret Handling
- API keys (`GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`) must stay in `.env` (gitignored).
- Never commit `.env`, `profile/*.json` (except `*.example.json`), databases, or generated artifacts.

## Reporting a Vulnerability
If you find a security issue (such as LaTeX injection, claim-guard bypass, secret logging, or unsafe automation behavior):
1. Please do **not** open a public issue with exploit details.
2. Open a GitHub Security Advisory on the repository or contact the maintainer privately via GitHub (`@Abhilash2240`).
3. Include minimal reproduction steps using synthetic/fake data.
