# AutoInternshipAI — an Antigravity plugin for internship & fresher job search (multi-agent, human-approved)

<p align="center">
  <img src="docs/assets/banner.svg" alt="AutoInternshipAI workflow banner: Discover, Filter and Score, Tailor and Verify, Human Gate" width="100%" />
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License" /></a>
  <a href=".github/workflows/ci.yml"><img src="https://github.com/Abhilash2240/AutoInternshipAI/actions/workflows/ci.yml/badge.svg" alt="CI Tests (Fake Data)" /></a>
  <a href="plugin.json"><img src="https://img.shields.io/badge/Antigravity-Plugin%20v1.0.0-0EA5E9.svg" alt="Antigravity Plugin" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB.svg" alt="Python 3.11+" /></a>
</p>

<p align="center">
  <strong>An India-first AI job search agent, internship finder, and Antigravity plugin that discovers public ATS postings, filters out ineligible roles, compiles a tailored one-page LaTeX resume strictly from your verified facts, and stops at human-approval gates before anything is sent or submitted.</strong>
</p>

---

## Table of Contents
- [What it does in 60 seconds](#what-it-does-in-60-seconds)
- [Architecture](#architecture)
- [Meet the agents](#meet-the-agents)
- [Safety promises](#safety-promises)
- [Quick start (5 steps)](#quick-start-5-steps)
- [Sample report & resume (synthetic data)](#sample-report--resume-synthetic-data)
- [Honest limitations](#honest-limitations)
- [Responsible use & Terms of Service](#responsible-use--terms-of-service)
- [FAQ](#faq)
- [Roadmap, Contributing, Credits & License](#roadmap-contributing-credits--license)

---

## What it does in 60 seconds

1. **Discovers roles from public ATS feeds** — queries configured Greenhouse, Lever, Ashby, SmartRecruiters, Workable, and Remotive feeds while respecting `robots.txt` and rate limits, plus generates pre-filtered search links for manual-only portals.
2. **Filters out what doesn't fit** — hard-filters US/UK/EU-only restrictions, Senior/Staff/Lead/II+ seniority, contract/freelance gigs, non-engineering roles (via a role-family allowlist + exclude second gate), wrong graduation batches, and excessive experience requirements, logging exact rejection phrases.
3. **Scores & flags transparently** — scores qualifying roles (`0–100`), separates batch-confirmed `APPLY` roles from `VERIFY_MANUALLY`, and parses INR/USD/EUR pay while keeping unlisted pay as `unknown`.
4. **Tailors a strict 1-page LaTeX resume from your real facts** — selects your best role track (`swe`, `backend`, `python`, `aiml`, `genai`, `fullstack`, `ai_evaluation_content`), expands/tunes layout spacing with `pdflatex` + PyMuPDF to fill one page without overflow, computes ATS keyword coverage, and audits every claim against your fact store.
5. **Prepares drafts, dry-run fills forms, and STOPS for you** — generates concise plain-text cover letters, interview prep notes, compose-only outreach drafts, and headed **Playwright** dry-run fills that leave the browser open for your manual consent, signature, and Submit click.

---

## Architecture

AutoInternshipAI ships as an **Antigravity plugin** (`plugin.json`, 7 `SKILL.md` agent skills, and 7 tool-scoped subagent definitions) backed by a modular Python package (`src/autointernship/`) and SQLite/SQLAlchemy database.

```mermaid
flowchart TB
    User["User / Windows 7 PM Task"] --> Mode{"Execution Mode"}
    Mode -- "classic (Default)" --> Orch["Classic Orchestrator (Deterministic Code)"]
    Mode -- "agentic (Opt-in)" --> Sup["LangGraph Supervisor (Bounded Budget & Concurrency)"]

    subgraph Specialists ["LangGraph Specialists (Bounded by JSON Schemas)"]
        FJ["Fit Judge Agent"]
        RS["Resume Strategist Agent"]
        VC["Verifier Critic Agent"]
        FA["Form Agent"]
        OP["Outreach Planner Agent"]
        IC["Interview Coach Agent"]
    end

    Sup --> FJ & RS & OP & IC
    RS --> VC
    Sup -. "Automatic Fallback on Error / Rate Limit" .-> Orch

    subgraph Tools ["Typed ToolRegistry (No Submit / Send / Scrape Tools Exist)"]
        T1["fetch_jobs & apply_hard_filters"]
        T2["score_job & search_facts"]
        T3["tailor_resume & compile_resume_pdf"]
        T4["verify_claims & check_pdf_parse"]
        T5["fill_form_dry_run & draft_outreach"]
        T6["list_tracker & update_tracker"]
    end

    Orch --> Tools
    FJ & RS & VC & FA & OP & IC --> Tools

    subgraph Gates ["Mandatory Human Gates"]
        H1["Review Daily Report & Claims Tables"]
        H2["Headed Browser Stops Before Consent / Submit"]
        H3["Explicit --confirm Required for Applied / Sent / Gmail Drafts"]
    end

    Tools --> H1 & H2 & H3
```

---

## Meet the agents

### Two Execution Modes
- **`classic` (default & automatic fallback):** Deterministic Python pipeline (`python -m autointernship daily`). Runs offline rule scoring, weighted track selection, LaTeX tailoring, claim checking, and report generation with zero LLM dependency.
- **`agentic` (opt-in):** LangGraph `StateGraph` supervisor (`python -m autointernship daily --mode agentic`) adding structured LLM evaluation, strategic ordering, and an adversarial sentence-level verifier critic with budget caps, caching, `temperature=0.0`/`seed=42`, and automatic degradation back to `classic` on any provider failure or budget limit.

### Agent Directory

| Agent / Component | What it does | Execution type |
| :--- | :--- | :--- |
| **Job Discovery Agent** (`agents/discovery.py`) | Fetches public ATS JSON feeds + Remotive, checks `robots.txt`, deduplicates URLs, records source health | Deterministic code |
| **Job Evaluation Agent** (`agents/evaluation.py`) | Applies mandatory hard filters (India eligibility, seniority, batch, experience, role-family gate) and scores `0–100` | Deterministic code (optional `--llm` blurb) |
| **Resume Tailoring Agent** (`agents/resume.py`) | Picks role track, aligns JD keywords, compiles 1-page `pdflatex` PDF, tunes layout fill, runs claim & parse guards | Deterministic code (optional `--llm` summary) |
| **Cover Letter Agent** (`agents/cover_letter.py`) | Generates `100–150` word grounded plain-text letters + answer bank responses (skips rejected jobs) | Deterministic code / optional LLM |
| **Application Automation Agent** (`agents/automation.py`) | Opens headed Playwright browser, fills verified profile fields & uploads resume, saves screenshot, keeps browser open for human review | Deterministic Playwright |
| **Tracker Agent** (`agents/tracker.py`) | Persists applications in SQLite (`data/autointernship.db`), detects duplicates, exports `tracker.xlsx` with plain Apply URLs | Deterministic code |
| **Interview Prep Agent** (`agents/interview_prep.py`) | Generates role-specific DSA/backend/AI questions anchored strictly to your real projects & self-assessed evidence | Deterministic code / optional LLM |
| **LangGraph Supervisor** (`agentic/graph.py`) | Plans discovery, bounded parallel job preparation, budget tracking, and fallback logging | LangGraph + code |
| **Fit Judge** (`agentic/specialists.py`) | Quotes batch/experience verbatim (substring + relevance validated); can only lower rank, flag `VERIFY_MANUALLY`, or set `LIKELY_REJECT` | LLM (Groq/Gemini) + code guards |
| **Resume Strategist** (`agentic/specialists.py`) | Proposes variant and project order strictly from `profile/master_resume_facts.json` IDs | LLM + code guard |
| **Verifier Critic** (`agentic/specialists.py`) | Independent critic auditing every generated resume summary, cover letter, and outreach sentence before code claim guard runs | LLM critic + deterministic fallback |
| **Form Agent** (`agentic/specialists.py`) | Proposes safe field mappings from profile, executing only through `fill_form_dry_run` | LLM + deterministic guard |
| **Outreach Planner** (`agentic/specialists.py`) | Ranks verified non-blocked contacts and drafts plain-text emails/notes respecting daily limits & suppression lists | LLM + deterministic linter |
| **Interview Coach** (`agentic/specialists.py`) | Produces mock prompts grounded in verified projects and confirmed `skills_self_assessed.json` evidence | LLM + code guard |

---

## Safety promises

Every safety promise is enforced in code — not only in prompts:

| Promise | How the code enforces it |
| :--- | :--- |
| **Never submits applications, clicks Apply, or signs forms** | `FORBIDDEN_TOOL_NAMES` in [`src/autointernship/tools.py`](src/autointernship/tools.py) omits `submit_application`, `click_submit`, `apply_now`, `tick_consent`, and `sign_form` from `ToolRegistry`; [`automation.py`](src/autointernship/agents/automation.py) blocks `CONSENT_RE` and `EEO_SALARY_RE` fields and stops open for manual action. |
| **State-changing CLI actions require `--confirm`** | [`src/autointernship/cli.py`](src/autointernship/cli.py) rejects `tracker --status Applied`, `outreach sent`, and `outreach draft --channel email` (Gmail compose) unless `--confirm` is explicitly passed; all 7 [`agents/*.md`](agents) forbid passing `--confirm`. |
| **No fabricated skills, metrics, or claims** | [`fact_check_text` and `verify_claims`](src/autointernship/agents/resume.py) check every number, tech term, placeholder, and banned exaggeration (`"led"`, `"deployed"`, `"production"`, `"hands-on experience"`) against `profile/master_resume_facts.json` and confirmed `profile/skills_self_assessed.json`. |
| **Hard filters cannot be overridden by any LLM** | `run_fit_judge` checks `apply_hard_filters` in code first and returns `REJECT` immediately for ineligible postings; quotes must be exact substrings and pass semantic relevance checks. |
| **Respects `robots.txt` & blocks forbidden portals** | [`discovery.py`](src/autointernship/agents/discovery.py) parses `robots.txt` per host; [`FORBIDDEN_FETCH_DOMAINS` in `outreach.py`](src/autointernship/agents/outreach.py) raises `PermissionError` before any fetch to LinkedIn, Wellfound, Internshala, Naukri, Cutshort, or Instahyre. |
| **No guessed emails, no auto-sent messages** | `OutreachManager` rejects `guessed=True` or missing `source_url`, auto-blocks accommodation/press/legal emails, enforces `GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.compose"]` (never send/read), and caps outreach volume. |
| **No CAPTCHA bypass & safe LaTeX compilation** | [`automation.py`](src/autointernship/agents/automation.py) never attempts CAPTCHA or anti-bot bypass (generates `copy_paste_sheet.md` when blocked); [`latex_renderer.py`](src/autointernship/latex_renderer.py) strips `\write18`/`\input`/`\include` via `DANGEROUS_TEX_CMDS_RE`, escapes all text, and compiles with `-no-shell-escape`. |

---

## Quick start (5 steps)

> **Platform note:** Tested end-to-end on **Windows 11** (PowerShell + MiKTeX + Playwright Chromium) and offline CI on **Ubuntu**. **macOS is untested** (likely needs TeX Live `pdflatex` and `launchd` instead of Task Scheduler). On **Ubuntu / Debian**, install TeX Live plus `cm-super` (needed by `microtype` for scalable T1 fonts):
> ```bash
> sudo apt-get install -y texlive-latex-base texlive-latex-recommended texlive-latex-extra texlive-fonts-recommended cm-super
> ```
>
> **CI Note:** GitHub Actions runs all tests offline against synthetic `*.example.json` data with `GROQ_API_KEY=""`, `GEMINI_API_KEY=""`, no secrets, mocked/local HTML forms under `xvfb-run`, and no live network calls to LLM APIs or ATS boards. Passing CI verifies deterministic filters, LaTeX rendering, claim guards, safety gates, and agent/tool wiring — it does **not** test live ATS feed uptime, real Groq/Gemini outputs or rate limits, Gmail OAuth drafting, Windows MiKTeX setup, or macOS compatibility.

### 1. Install the Antigravity plugin
```bash
agy plugin install https://github.com/Abhilash2240/AutoInternshipAI
```

### 2. Clone locally and run the setup script
```powershell
git clone https://github.com/Abhilash2240/AutoInternshipAI.git
cd AutoInternshipAI

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
python -m playwright install chromium
python scripts/setup.py
```

*(Windows only — install MiKTeX for 1-page LaTeX resumes and optionally register the 7:00 PM daily run:)*
```powershell
winget install MiKTeX.MiKTeX --accept-package-agreements --accept-source-agreements
initexmf --set-config-value="[MPM]AutoInstall=1"
powershell -ExecutionPolicy Bypass -File scripts/register_scheduler.ps1
```

### 3. Create your private profile from the `.example.json` templates
`scripts/setup.py` copies `.example.json` templates into gitignored files. Fill them with **your real details**:
- `profile/profile.json` — contact info, location, target roles, graduation year, availability (leave unknowns as `"TODO"` so the agent asks instead of guessing).
- `profile/filters.json` — INR pay thresholds, allowed batches, India/remote rules, role-family allowlist.
- `profile/master_resume_facts.json` — your verified education, verbatim project bullets, skills, achievements, and certifications.
- `.env` — optional `GROQ_API_KEY` / `GEMINI_API_KEY` / `OPENROUTER_API_KEY` (only needed if you opt into LLM features or `--mode agentic`).

### 4. Run diagnostics & your first daily pipeline
```powershell
python -m autointernship doctor
python -m autointernship daily
```
To try the opt-in LangGraph multi-agent mode (with automatic fallback to `classic`):
```powershell
python -m autointernship daily --mode agentic
```

### 5. Read the daily report & dry-run a form
Open `output/YYYY-MM-DD/daily_report_YYYY-MM-DD.md` (or `.html`) to inspect qualifying `APPLY` roles, `VERIFY_MANUALLY` roles, ATS keyword coverage, claims tables, and portal search links. When you want to prepare an application form visibly:
```powershell
python -m autointernship fill --job-id 1
```
Playwright opens Chromium, fills verified profile fields, leaves consent/EEO/signature fields blank, saves a screenshot, and stays open until you type `done` or finish reviewing.

---

## Sample report & resume (synthetic data)

All names, emails, universities, and projects below are **100% fictional** example data from [`profile/master_resume_facts.example.json`](profile/master_resume_facts.example.json):

### Sample Daily Report Excerpt
```markdown
# AutoInternshipAI Daily Report — 2026-01-15

## Summary
- **New verified opportunities discovered:** 4 (raw scanned: 218, duplicates skipped: 12)
- **Evaluated this run:** 4 (APPLY: 1, VERIFY_MANUALLY: 1, MAYBE: 0, REJECT: 2)
- **Apply Now qualification bar:** Score >= 60.0, role-family allowlisted, batch confirmed (`never_pad=True`)
- **Safety:** Automated daily run NEVER opens application forms or submits applications.

## Apply Now — New Today (Score >= 60.0)
### DemoAI Labs — Backend Software Engineer Intern (Score: 84.0/100 | APPLY | NEW)
- **Location:** Bengaluru, India | **Work Mode:** `onsite` | **Compensation:** ₹35,000/month | **Experience:** 0-1 years
- **Batch Evidence:** Open to 2027 batch engineering undergraduates
- **Recommended Resume:** `backend` (`output/2026-01-15/demoai-labs_backend-software-engineer-intern_2026-01-15/demoai-labs_backend-software-engineer-intern_2026-01-15_resume.pdf`)
- **ATS Coverage:** before `68.2%` -> after `86.4%` | **Strong matched:** Python, FastAPI, SQL, Docker, REST APIs | **Missing:** Redis
```

### Sample Tailored 1-Page LaTeX Resume (`Your Name`, rendered via `pdflatex`)
Compiled directly from [`templates/resume.tex.j2`](templates/resume.tex.j2) and [`profile/master_resume_facts.example.json`](profile/master_resume_facts.example.json):

<p align="center">
  <img src="docs/assets/sample-resume-fake.png" alt="Sample one-page LaTeX resume rendered from fictional data for Your Name" width="680" />
</p>

---

## Honest limitations

- **Depends on public ATS feeds:** Results only include companies whose Greenhouse, Lever, Ashby, SmartRecruiters, Workable, or Remotive feeds are public and configured in `config/sources.json`.
- **Few fresher/intern roles exist in feeds:** Most public ATS listings target experienced engineers; many daily runs return only 0–3 qualifying `APPLY` matches. Never lower eligibility gates just to inflate lists.
- **Manual-only portals stay manual:** Sites whose `robots.txt` or terms forbid scraping (LinkedIn, Wellfound, Naukri, Internshala, Cutshort, Instahyre) are **not scraped** — the report builds pre-filtered search links for you to open manually.
- **Match score is a heuristic:** Classic match scoring (`0–100`) uses weighted keyword, role-fit, location, pay, and batch rules rather than true recruiter calibration.
- **Agentic mode is not proven more accurate at scale:** On our small local gold evaluation set (where only ~3 items were `APPLY`), agentic mode improved rejection of one mid-level role (`94.3%` vs `92.9%` overall agreement with `100%` run-to-run consistency at `temp=0`), which is too small a sample to claim broad accuracy superiority — hence `classic` stays the default.
- **Windows scheduler requires an awake machine:** Scheduled 7:00 PM runs only fire while your laptop is powered on and connected to the internet.
- **Free LLM tiers have rate limits:** Groq and Gemini free tiers enforce tokens/requests-per-minute limits; heavy runs may pause on backoff or degrade cleanly to `classic`.
- **No affiliation:** AutoInternshipAI is an independent open-source project and is not affiliated with, endorsed by, or sponsored by Google, Anthropic, Groq, MiKTeX, or any employer or ATS platform named in source configs.

---

## Responsible use & Terms of Service

You are solely responsible for following the terms of service of every job board and company website you visit, verifying every detail on your tailored resume and application form, and clicking Submit yourself. **Do not** use this project to mass-apply, fabricate experience, bypass CAPTCHAs, or send unsolicited bulk outreach.

---

## FAQ

**Does it auto-apply to jobs for me?**  
No. No auto-submit tool exists in `ToolRegistry`. Playwright stops with the browser visible before Submit, consent checkboxes, e-signatures, and EEO/salary fields so you review and submit manually.

**Can it find private recruiter emails?**  
No. It never guesses, constructs, or SMTP-verifies email addresses, and never scrapes LinkedIn. It records explicitly published addresses (with `source_url`), blocks accommodation/press/legal inboxes from application outreach, and saves local compose-only drafts you send yourself.

**Does it work with Claude / Claude Code?**  
The skills follow the shared [`SKILL.md`](skills/autointernship-orchestrator/SKILL.md) convention originally inspired by Claude skills, and the Python CLI runs standalone anywhere. However, the Antigravity plugin layout (`plugin.json` + `agents/*.md`) in this release has been validated with Antigravity (`agy plugin validate --strict`) and has **not** been tested directly inside Claude Code.

---

## Roadmap
- Interactive setup wizard (`python -m autointernship init`) to convert an existing PDF resume into `profile/master_resume_facts.json` locally.
- Native cross-platform macOS (`launchd`) / Linux (`systemd --user`) daily scheduler templates.
- Optional PostgreSQL Docker Compose profile alongside SQLite.
- Additional verified public ATS adapters as endpoints stabilize.

## Contributing
See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). All pull requests must keep safety gates intact and run offline tests on synthetic data only.

## Credits
Adapted from **[AutoInternshipClaude](https://github.com/pqthangv/AutoInternshipClaude)** by Thang Phung (MIT License). See [ATTRIBUTION.md](ATTRIBUTION.md) and [MIGRATION.md](MIGRATION.md) for what was reused, replaced, and dropped.

## License
Released under the [MIT License](LICENSE).

---

*Star the repo if it helped organize your internship search safely.*
