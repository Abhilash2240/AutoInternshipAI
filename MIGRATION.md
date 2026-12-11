# Migration Notes: AutoInternshipClaude -> AutoInternshipAI

AutoInternshipAI adapts `pqthangv/AutoInternshipClaude` (MIT, designed for Claude Desktop / Cowork / Chrome extension and US internship boards) for Google Antigravity, standalone Python + Playwright execution, and India-first job search.

## What Was Reused / Adapted
- **Fact-checking & ATS checks:** Reimplemented in `src/autointernship/agents/resume.py`, `latex_renderer.py`, and `cover_letter.py` (`fact_check_text`, sentence-level `verify_claims`, and PyMuPDF `check_pdf_parse`).
- **URL normalization & deduplication:** Adapted into `src/autointernship/utils/dedupe.py`.
- **Excel tracker & locking:** Adapted into `src/autointernship/agents/tracker.py` backed by SQLAlchemy SQLite (`data/autointernship.db`).
- **Form-filling safety boundaries:** Adapted label matching and sensitive/consent/EEO blocking into `src/autointernship/agents/automation.py` via Playwright.

## What Was Replaced
- **Claude Desktop / Cowork-only orchestration** -> Standalone CLI & Python package (`src/autointernship/`) with deterministic `classic` default, optional `agentic` LangGraph supervisor mode, and Antigravity plugin skills/agents (`plugin.json`, `skills/`, `agents/`).
- **Chrome extension (`autointernship/`)** -> Headed Playwright persistent browser context (`browser_profile/`) that fills verified fields and stays open without submitting or ticking consent boxes.
- **US-only internship repos** -> Configurable public ATS discovery (`config/sources.example.json` spanning Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Remotive, plus `robots.txt`-compliant portal search links), 2-gate role-family allowlisting, India-only eligibility filtering, batch & experience checks, and INR/USD/EUR pay parsing.

## What Was Dropped
- The bundled Chrome extension (`autointernship/`).
- Any autonomous "Submit" or consent-ticking mode — consent, signatures, EEO fields, CAPTCHAs, and Submit always stay strictly manual.
- Hardcoded US college lists and GitHub star-chart workflow scripts.
