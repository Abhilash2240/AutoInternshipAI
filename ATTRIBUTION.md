# Attribution

AutoInternshipAI adapts concepts and selected verification patterns from:

- **AutoInternshipClaude** by Thang Phung
  - Repository: https://github.com/pqthangv/AutoInternshipClaude
  - License: MIT License (`Copyright (c) 2026 Thang Phung`)

## Reused / Adapted MIT Concepts
- Strict fact-checking principles (`check_resume.py` pattern: verifying no ungrounded numbers, terms, or placeholders enter tailored resumes or cover letters).
- ATS parse verification patterns (`ats_check.py`: single-column layout, clean text extraction order, preserved contact hyperlinks).
- Excel tracker formatting and URL-normalization / duplicate-detection ideas.
- Browser field-mapping heuristics and strict consent/sensitive/submit-stop boundaries.

## Original AutoInternshipAI Components
- Modular Python package (`src/autointernship/`) backed by SQLAlchemy + SQLite (with clean PostgreSQL path).
- India-first job discovery, INR/USD/EUR compensation parsing, graduation-batch eligibility, seniority/role-family gating, and strict India-only eligibility enforcement.
- Configurable multi-provider LLM client (Groq, Gemini, OpenRouter, OpenAI-compatible).
- Playwright persistent-profile dry-run form helper (replacing the Chrome extension) with strict stop-before-submit guarantees.
- LaTeX + Jinja2 + PyMuPDF 1-page resume renderer with automatic layout tuning and claim-level verification.
- Optional LangGraph supervisor + specialist agent mode with deterministic classic fallback and CLI `--confirm` safety gates.
- Antigravity plugin (`plugin.json`, 7 skills, 7 tool-scoped agents) and Windows Task Scheduler helper scripts.
